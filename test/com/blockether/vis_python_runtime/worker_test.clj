(ns com.blockether.vis-python-runtime.worker-test
  "`vis-python-worker`: the interpreter as a program of its own.

   A host runs many sessions and gives each one a worker process, so what a
   worker must get right is the WIRE — one JSON line per message, requests from
   the parent, `host` requests back — and its life: connect first, serve until
   the parent hangs up, then leave. The cases drive a real worker over a real
   unix socket, the way vis does. The same drive runs against the JVM class and,
   when `worker-image` has built one beside the cdylib, the native image."
  (:require [clojure.java.io :as io]
            [clojure.data.json :as json]
            [clojure.string :as str]
            [clojure.test :refer [deftest is testing]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness])
  (:import [com.blockether.vispython Json Native Worker]
           [java.security MessageDigest]
           [java.util Base64 HexFormat]
           [java.io BufferedReader BufferedWriter File InputStreamReader OutputStreamWriter]
           [java.net StandardProtocolFamily UnixDomainSocketAddress]
           [java.nio.channels Channels ServerSocketChannel SocketChannel]
           [java.nio.charset StandardCharsets]
           [java.nio.file Files Path]
           [java.util.concurrent TimeUnit]))

(deftest json-round-trip-test
  (testing "every JSON value the wire carries survives write and parse"
    (let [value
          {"op" "run"
           "id" 7
           "code" "print('zażółć \"q\" \\ \n')"
           "nested" [1 2.5 true false nil {"k" []}]}

          text
          (Json/write value)]

      (is (= value (Json/parse text)))
      (is (= value (json/read-str text)) "and clojure.data.json reads the same value")
      (is (= value (Json/parse (json/write-str value))) "and reads what clojure.data.json wrote")))
  (testing "an incomplete or trailing text is refused, never half-read"
    (is (thrown? Exception (Json/parse "{\"a\": 1")))
    (is (thrown? Exception (Json/parse "1 2")))
    (is (thrown? Exception (Json/object "[1]")))))

(defn- jvm-argv
  "Run the worker CLASS on this JVM, from this suite's own classpath."
  [socket home]
  [(str (System/getProperty "java.home")
        File/separator
        "bin"
        File/separator
        (if (str/starts-with? (Native/platform) "windows-") "java.exe" "java"))
   (str "-Duser.home=" home) (str "-XX:ErrorFile=" home "/hs_err_pid%p.log")
   "--enable-native-access=ALL-UNNAMED" "-cp" (System/getProperty "java.class.path")
   "com.blockether.vispython.Worker" socket])

(defn- image-argv
  "Run the native image `worker-image` built, when there is one."
  []
  (when-let [executable (runtime/resolve-worker)]
    (fn [socket home]
      [executable (str "-Duser.home=" home) socket])))

(defn- start!
  "Listen on a fresh unix socket, start the worker with `argv` and answer the
   accepted connection together with the process and its log.

   Unix socket paths are bounded: use /tmp on macOS and the platform temp
   directory on Windows, never an invented POSIX path on that platform."
  [argv & [environment]]
  (let [home
        (harness/temp-dir "vis-worker-home")

        path
        (str (io/file (if (str/starts-with? (Native/platform) "windows-")
                        (System/getProperty "java.io.tmpdir")
                        "/tmp")
                      (str "vw-" (System/nanoTime) ".sock")))

        server
        (doto (ServerSocketChannel/open StandardProtocolFamily/UNIX)
          (.bind (UnixDomainSocketAddress/of path)))

        log
        (File/createTempFile "vis-worker" ".log")

        builder
        (doto (ProcessBuilder. ^java.util.List (argv path home))
          (.redirectErrorStream true)
          (.redirectOutput log))

        _
        (do (.put (.environment builder) Native/NATIVE_PATH_ENV (:path (runtime/resolve-library)))
            (.putAll (.environment builder) (or environment {})))

        process
        (.start builder)

        accept
        (future (.accept server))

        channel
        (deref accept 60000 ::timeout)]

    (when (= ::timeout channel)
      (.destroyForcibly process)
      (throw (ex-info "the worker never connected" {:argv (argv path home) :log (slurp log)})))
    (.close server)
    (when-not (str/starts-with? (Native/platform) "windows-")
      (Files/deleteIfExists (Path/of path (make-array String 0))))
    {:process process
     :log log
     :home home
     :socket-path path
     :channel channel
     :reader (BufferedReader. (InputStreamReader. (Channels/newInputStream ^SocketChannel channel)
                                                  StandardCharsets/UTF_8))
     :writer (BufferedWriter. (OutputStreamWriter. (Channels/newOutputStream ^SocketChannel channel)
                                                   StandardCharsets/UTF_8))
     :tools (atom {})
     :sequence (atom 0)}))

(defn- send!
  [{:keys [^BufferedWriter writer]} message]
  (.write writer ^String (json/write-str message))
  (.write writer "\n")
  (.flush writer))

(defn- request!
  "Ask the worker one thing and answer its reply, serving every `host` request
   it makes on the way — a block calling a tool is waiting on this same socket."
  [{:keys [^BufferedReader reader tools sequence] :as worker} op & {:as fields}]
  (let [id (swap! sequence inc)]
    (send! worker
           (assoc fields
             "op" op
             "id" id))
    (loop []

      (let [line (.readLine reader)]
        (when (nil? line)
          (throw (ex-info "the worker hung up" {:op op :log (slurp (:log worker))})))
        (let [message (json/read-str line)]
          (cond (= "output" (get message "event")) (do (when-let [output (:output worker)]
                                                         (swap! output conj message))
                                                       (recur))
                (= "host" (get message "op"))
                (let [tool (get @tools (get message "tool"))
                      args (get (json/read-str (get message "payload")) "args")]

                  (send! worker
                         (if tool
                           {"id" (get message "id") "value" (json/write-str {"value" (tool args)})}
                           {"id" (get message "id")
                            "error" (str "no tool named " (get message "tool"))}))
                  (recur))
                (= "host_call" (get message "op"))
                (let [tool (get @tools (get message "service"))]
                  (send! worker
                         (assoc (if tool
                                  (tool message)
                                  {"error" {"code" "unknown_tool" "message" "No test handler."}})
                           "id" (get message "id")))
                  (recur))
                (= id (get message "id")) message
                :else (recur)))))))

(defn- value!
  [worker op & {:as fields}]
  (let [reply (apply request! worker op (mapcat identity fields))]
    (is (nil? (get reply "error")) (str op " failed: " (get reply "error")))
    (get reply "value")))

(defn- value-with-output!
  [worker op & fields]
  (reset! (:output worker) [])
  (let [value (apply value! worker op fields)]
    (assoc value "stdout" (apply str (map #(get % "data") @(:output worker))))))

(defn- queued-cancel!
  "Hold the active eval at a host call while the reader handles queued cancels."
  [{:keys [sequence] :as worker}]
  (let [run (future
              (let [send (fn [op fields]
                           (let [id (swap! sequence inc)]
                             (send! worker
                                    (assoc fields
                                      "id" id
                                      "op" op))
                             id))
                    read #(when-let [line (.readLine ^BufferedReader (:reader worker))]
                            (json/read-str line))
                    active (send "eval" {"block" "hold" "source" "sample_answer('hold')"})
                    call (read)
                    queued (send "eval" {"block" "queued" "source" "print('Queued source ran.')"})
                    cancelled (send "cancel" {"call" "queued"})
                    unrelated (send "cancel" {"call" "unused"})]

                (is (= "hold" (get call "call")))
                (is (= {"id" cancelled "value" {}} (read)))
                (is (= {"id" unrelated "value" {}} (read)))
                (send! worker {"id" (get call "id") "value" nil})
                (is (= active (get (read) "id")))
                (loop [output []]
                  (let [frame (read)]
                    (if (= "output" (get frame "event"))
                      (recur (conj output frame))
                      (do (is (empty? output))
                          (is (= queued (get frame "id")))
                          (is (= "cancelled" (get-in frame ["value" "error" "code"])))
                          (is (true? (get-in frame ["value" "settled"])))))))))]
    (try (is (not= ::timeout (deref run 10000 ::timeout))) (finally (future-cancel run)))))

(defn- parked-call!
  "Hold the active eval at a host call while the reader parks and resumes it."
  [{:keys [sequence] :as worker}]
  (let [run (future
              (let [send (fn [op fields]
                           (let [id (swap! sequence inc)]
                             (send! worker (assoc fields "id" id "op" op))
                             id))
                    read #(when-let [line (.readLine ^BufferedReader (:reader worker))]
                            (json/read-str line))
                    active (send "eval" {"block" "parked" "source" "sample_answer('wait')"})
                    call (read)
                    park (send "park_eval" {"block" "parked" "budget_ms" 1000})]
                (is (= "parked" (get call "call")))
                (is (= {"id" park "value" {"park" park}} (read)))
                (let [again (send "park_eval" {"block" "parked" "budget_ms" 1000})]
                  (is (= [again "invalid_park"] ((juxt #(get % "id") #(get-in % ["error" "code"])) (read)))))
                (let [resume (send "resume_eval" {"block" "parked" "park" park})]
                  (is (= {"id" resume "value" {"park" park}} (read))))
                (send! worker {"id" (get call "id") "value" nil})
                (loop []
                  (let [frame (read)]
                    (if (= "output" (get frame "event"))
                      (recur)
                      (do (is (= active (get frame "id")))
                          (is (nil? (get-in frame ["value" "error"])))))))
                (let [late (send "park_eval" {"block" "parked" "budget_ms" 1000})]
                  (is (= "unknown_call" (get-in (read) ["error" "code"])))
                  late)))]
    (try (is (not= ::timeout (deref run 10000 ::timeout))) (finally (future-cancel run)))))

(harness/defbuilt-test
  session-package-test
  (if-let [package (System/getenv "VIS_PYTHON_SESSION_PACKAGE")]
    (let [root (io/file package)
          manifest (json/read-str (slurp (io/file root "vis-runtime.json") :encoding "UTF-8"))
          commands (cons (get manifest "commands")
                         (map #(get % "commands") (vals (get manifest "platforms"))))
          windows? (str/starts-with? (Native/platform) "windows-")
          command (get-in manifest
                          (if windows?
                            ["platforms" (Native/platform) "commands" "session"]
                            ["commands" "session"]))]

      (is (not-any? #(or (= "jre" (.getName ^File %))
                         (str/ends-with? (str/lower-case (.getName ^File %)) ".jar"))
                    (file-seq root)))
      (is (every? #(not-any? (fn [arg]
                               (re-find #"(?i)(^|[/\\])java(?:\.exe)?$" arg))
                             (mapcat identity (vals %)))
                  commands))
      (is (= [(if windows? "vis-python-session.exe" "vis-python-session") "${control_socket}"
              "${scratch_dir}" "${runtime_dir}"]
             command))
      (let [{:keys [^Process process ^SocketChannel channel ^File log] :as worker}
            (start! (fn [socket scratch]
                      [(str (io/file root (first command))) socket scratch (str root)])
                    {Native/NATIVE_PATH_ENV (str (io/file root "wrong-library"))
                     "VIS_PYTHON_HOME" (str (io/file root "wrong-interpreter"))})
            worker (assoc worker :output (atom []))]

        (try
          (is (= "invalid_eval"
                 (get-in (request! worker "eval" "source" "print(1)") ["error" "code"])))
          (is (= "invalid_hello"
                 (get-in (request! worker "hello" "role" "extension" "protocol_version" 1)
                         ["error" "code"])))
          (let [hello (value! worker
                              "hello"
                              "role" "session"
                              "protocol_version" 1
                              "limits" {"settings" {"tls_strict" false}})]
            (is (= 1 (get hello "protocol_version")))
            (is (contains? (set (get hello "capabilities")) "session_context"))
            (is (contains? (set (get hello "capabilities")) "prompt_sections"))
            (is (contains? (set (get hello "capabilities")) "chunked_session"))
            (is (contains? (set (get hello "capabilities")) "eval_park"))
            (is (contains? (set (get hello "capabilities")) "format_source")))
          ;; A new worker reads the bytecode that the package build compiled, and
          ;; writes none. Its scratch is new, so a compile there is never reused.
          (let [compiled (fn [dir]
                           (->> (file-seq (io/file dir))
                                (map #(.getName ^File %))
                                (filter #(re-matches #"(base_events|vis_runtime)\.cpython-.*\.pyc"
                                                     %))
                                set))]
            (is (empty? (compiled (:home worker))))
            (is (= 2 (count (compiled root)))))
          (is (= {"source" "x = await answer(\"yes\")\n"}
                 (value! worker "format_source" "source" "x=await answer('yes')")))
          (is (=
                "False\n"
                (get
                  (value-with-output!
                    worker
                    "eval"
                    "block" "tls"
                    "source"
                    (str
                      "import ssl\n"
                      "context = ssl.create_default_context()\n"
                      "assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED\n"
                      "print(bool(context.verify_flags & ssl.VERIFY_X509_STRICT))\n"
                      "del ssl, context"))
                  "stdout")))
          (reset! (:output worker) [])
          (let [source "print(72)"
                bytes (.getBytes source StandardCharsets/UTF_8)
                encoded (.encodeToString (Base64/getEncoder) bytes)
                seal {"size" (alength bytes)
                      "digest" (.formatHex (HexFormat/of)
                                           (.digest (MessageDigest/getInstance "SHA-256") bytes))}
                upload!
                (fn [offset data]
                  (request! worker "state_chunk" "action" "write" "offset" offset "data" data))]

            (doseq [[offset data] [[0 encoded] [10 encoded]
                                   [9 (apply str (repeat (inc (* 1024 1024)) "A"))]]]
              (is (= {} (get (upload! 0 encoded) "value")))
              (is (= "invalid_state_transfer" (get-in (upload! offset data) ["error" "code"])))
              (is (= "invalid_eval"
                     (get-in (request! worker "eval" "block" "broken-chunk" "source_ref" seal)
                             ["error" "code"]))))
            (is (= {} (get (upload! 0 encoded) "value")))
            (is (= "invalid_eval"
                   (get-in (request! worker
                                     "eval"
                                     "block" "short-chunk"
                                     "source_ref" (update seal "size" inc))
                           ["error" "code"])))
            (is (= {} (get (upload! 0 encoded) "value")))
            (is (= "72\n"
                   (get (value-with-output! worker "eval" "block" "ref" "source_ref" seal)
                        "stdout")))
            (reset! (:output worker) []))
          (is (= "invalid_facts"
                 (get-in (request! worker "prompt_sections" "facts" []) ["error" "code"])))
          (let [manifest (json/read-str (slurp (io/file root "vis-runtime.json") :encoding "UTF-8"))
                prompts (get-in manifest ["session" "prompts"])
                fallback (value! worker "prompt_sections" "facts" {})
                off (value! worker "prompt_sections" "facts" {"bound_tools" []})
                on (value! worker
                           "prompt_sections"
                           "facts"
                           {"bound_tools" ["session.shell" "session.show_attachment"
                                           "session.attach"]})]

            (is (= (get prompts "core") (get fallback "core") (get off "core") (get on "core")))
            (is (= (str/trimr (get prompts "capabilities")) (get fallback "capabilities")))
            ;; The worker names the shell verb `powershell` on native Windows.
            (let [verb (if windows? "powershell" "bash")]
              (is (str/includes? (get off "capabilities") (str "`" verb "` is not bound")))
              (is (str/includes? (get on "capabilities") "`attach`, `show_attachment`"))
              (is (str/includes? (get on "capabilities")
                                 (str "Use the sandbox `" verb "` verb.")))
              (is (str/includes? (get on "capabilities") "waits up to 30 seconds"))
              (is (str/includes? (get on "capabilities") "`session[\"shells\"]`"))))
          (is (= "unsupported_op" (get-in (request! worker "exec") ["error" "code"])))
          (is (= {}
                 (value! worker
                         "bind_data"
                         "slots"
                         (let [row
                               {"name" "project_root_path" "path" (str root) "mode" "read-only"}]
                           {"session_context" {"session" {"root" (str root)
                                                          "vc" {"kind" "git"}
                                                          "access" {"filesystem_roots" [row]}}
                                               "filesystem_roots" [row]}}))))
          (is (= {"stdout" "" "settled" true}
                 (value! worker
                         "eval"
                         "block" "context"
                         "source"
                         (str
                           "assert isinstance(project_root_path, Path)\n"
                           "assert session.root == str(project_root_path)\n"
                           "assert session.vc.kind == 'git'\n"
                           "assert session.access.filesystem_roots[0].name == 'project_root_path'\n"
                           "try:\n  session.vc['kind'] = 'none'\n"
                           "except TypeError:\n  pass\n"
                           "else:\n  raise AssertionError('The session view accepted a write.')")
                         "limits" {})))
          (is (= {"stdout" "" "settled" true}
                 (value! worker
                         "eval"
                         "block" "one"
                         "source" "n = list(range(6)); payload = b'x' * 2000000; print(len(n) * 7)"
                         "limits" {})))
          (is (= "42\n" (apply str (map #(get % "data") @(:output worker)))))
          (let [saved (value! worker "capture")]
            (is (= {"n" "variable" "payload" "variable"} (get saved "inventory")))
            (is (string? (get-in saved ["values" "payload"])))
            (is (empty? (get saved "omissions")))
            (is (= "restore_failed"
                   (get-in (request! worker "restore" "values" {"n" "?"}) ["error" "code"]))))
          (reset! (:output worker) [])
          (let [fault (value! worker
                              "eval"
                              "block" "two"
                              "source" "print(len(n)); raise ValueError('Example fault')")]
            (is (= "" (get fault "stdout")))
            (is (= "6\n" (apply str (map #(get % "data") @(:output worker)))))
            (is (= true (get fault "settled")))
            (is (= "guest_error" (get-in fault ["error" "code"])))
            (is (str/includes? (get-in fault ["error" "message"]) "Example fault")))
          (let [row {"tool" "sample/answer"
                     "summary" "Return one answer."
                     "contract" {"parameters" [{"name" "query" "required" true}
                                               {"name" "limit" "required" false}]}}
                calls (atom [])]

            (swap! (:tools worker) assoc
              "sample/answer"
              (fn [frame]
                (swap! calls conj (dissoc frame "id"))
                (if (= "bad" (get-in frame ["payload" "query"]))
                  {"error" {"code" "refused" "message" "Example refusal." "data" {"why" 7}}}
                  {"value" [42 nil]})))
            (is (= {} (value! worker "bind_tools" "add" [row] "remove" [])))
            (is (= {} (value! worker "bind_data" "slots" {"checkpoint_slot" {"items" [1]}})))
            (let [saved (value! worker "capture")]
              (doseq [name ["checkpoint_slot" "sample_answer"]
                      field ["values" "inventory" "omissions"]]

                (is (not (contains? (get saved field) name)))))
            (is (= "[42, None]\n"
                   (get (value-with-output!
                          worker
                          "eval"
                          "block" "three"
                          "source" "saved = sample_answer; print(sample_answer('tea', limit=2))")
                        "stdout")))
            (is (= [{"op" "host_call"
                     "call" "three"
                     "service" "sample/answer"
                     "payload" {"query" "tea" "limit" 2}}]
                   @calls))
            (is
              (=
                "refused 7\n"
                (get
                  (value-with-output!
                    worker
                    "eval"
                    "block" "four"
                    "source"
                    (str
                      "try:\n  sample_answer('bad')\n"
                      "except Exception as e:\n  print(e.vis_data['code'], e.vis_data['data']['why'])"))
                  "stdout")))
            (is (= "[42, None] [42, None]\n"
                   (get (value-with-output! worker
                                            "eval"
                                            "block" "parallel"
                                            "source"
                                            (str
                                              "import _vis_host, threading\n"
                                              "print(*_vis_host.par([lambda: sample_answer('one'), "
                                              "lambda: sample_answer('two')]))"))
                        "stdout")))
            (is (= #{"one" "two"} (set (map #(get-in % ["payload" "query"]) (drop 2 @calls)))))
            (is (= "tool_not_bound\n"
                   (get (value-with-output!
                          worker
                          "eval"
                          "block" "other-thread"
                          "source"
                          (str "import threading\n"
                               "def outside_block():\n" "  try: sample_answer('outside')\n"
                               "  except Exception as e: print(e.vis_data['code'])\n"
                               "t = threading.Thread(target=outside_block); t.start(); t.join()"))
                        "stdout")))
            (queued-cancel! worker)
            (parked-call! worker)
            (is (= {} (value! worker "bind_tools" "add" [] "remove" ["sample/answer"])))
            (is (= "False\n"
                   (get (value-with-output! worker
                                            "eval"
                                            "block" "five"
                                            "source" "print('sample_answer' in globals())")
                        "stdout")))
            (doseq [source ["saved('tea')"
                            (str "import _vis_host, json; print(json.loads("
                                 "_vis_host.call('sample/answer', '{}'))['error']['code'])")]]
              (let [result (value-with-output! worker "eval" "block" "six" "source" source)]
                (is (str/includes? (or (get-in result ["error" "message"]) (get result "stdout"))
                                   "tool_not_bound"))))
            (is (= 4 (count @calls)))
            (is (= {} (value! worker "bind_data" "slots" {"test_data" {"text" ["quote \" Ω"]}})))
            (is (= "quote \" Ω\n"
                   (get (value-with-output! worker
                                            "eval"
                                            "block" "seven"
                                            "source" "print(test_data['text'][0])")
                        "stdout")))
            (is (str/includes? (get-in (value-with-output! worker
                                                           "eval"
                                                           "block" "eight"
                                                           "source" "test_data['text'] = 'updated'")
                                       ["error" "message"])
                               "TypeError")))
          (doseq [source [(str "open(" (json/write-str (str log)) ").read()")
                          "import socket; socket.socket()"]]
            (is (str/includes? (get-in
                                 (value-with-output! worker "eval" "block" "denied" "source" source)
                                 ["error" "message"])
                               "PermissionError")))
          (reset! (:output worker) [])
          (let [many
                (value! worker "eval" "block" "many" "source" "for i in range(5000): print(i)")]
            (is (nil? (get many "error")) (pr-str many))
            (is (= (apply str (map #(str % "\n") (range 5000)))
                   (apply str (map #(get % "data") @(:output worker)))))
            (is (< (count @(:output worker)) 100)))
          (reset! (:output worker) [])
          (let [large (value! worker "eval" "block" "three" "source" "print('x' * 8388609)")]
            (is (= "output_limit" (get-in large ["error" "code"])))
            (is (= 8388608 (reduce + (map #(count (get % "data")) @(:output worker))))))
          (is (= {} (value! worker "stop")))
          (.close channel)
          (when (is (.waitFor process 5 TimeUnit/SECONDS) (slurp log))
            (is (zero? (.exitValue process)) (slurp log)))
          (finally (.destroyForcibly process)
                   (.close channel)
                   (.waitFor process 5 TimeUnit/SECONDS)
                   (Files/deleteIfExists (Path/of (:socket-path worker) (make-array String 0)))
                   (.delete log)))))
    (println "SKIP session-package-test - set VIS_PYTHON_SESSION_PACKAGE to a staged package.")))

(harness/defbuilt-test
  session-worker-exits-cleanly-after-tls-use
  ;; The exit handlers of OpenSSL raced the thread destructor of the lane
  ;; thread. About 8 in 100 stops ended with SIGSEGV on macOS.
  (when-let [package (System/getenv "VIS_PYTHON_SESSION_PACKAGE")]
    (let [root (io/file package)
          windows? (str/starts-with? (Native/platform) "windows-")
          exe (str (io/file root (if windows? "vis-python-session.exe" "vis-python-session")))
          codes (vec
                  (for [n (range 40)]
                    (let [{:keys [^Process process ^SocketChannel channel ^File log] :as worker}
                          (start! (fn [socket scratch]
                                    [exe socket scratch (str root)]))]
                      (try (value! worker "hello" "role" "session" "protocol_version" 1 "limits" {})
                           (value! worker
                                   "eval"
                                   "block" (str "tls-" n)
                                   "source" (str "import ssl, secrets\n"
                                                 "ctx = ssl.create_default_context()\n"
                                                 "secrets.token_bytes(16)"))
                           (value! worker "stop")
                           (.close channel)
                           (if (.waitFor process 10 TimeUnit/SECONDS) (.exitValue process) :timeout)
                           (finally (.destroyForcibly process)
                                    (.close channel)
                                    (Files/deleteIfExists (Path/of (:socket-path worker)
                                                                   (make-array String 0)))
                                    (.delete log))))))]

      (is (every? zero? (map #(if (number? %) % -1) codes)) (pr-str (frequencies codes))))))

(harness/defbuilt-test
  session-worker-imports-asyncio-after-hello-when-idle
  ;; asyncio took about 15 ms of each hello. The hello does not import it now.
  ;; The worker imports it when it waits for its first block.
  (when-let [package (System/getenv "VIS_PYTHON_SESSION_PACKAGE")]
    (let [root (io/file package)
          windows? (str/starts-with? (Native/platform) "windows-")
          exe (str (io/file root (if windows? "vis-python-session.exe" "vis-python-session")))
          {:keys [^Process process ^SocketChannel channel ^File log] :as worker}
          (start! (fn [socket scratch]
                    [exe socket scratch (str root)])
                  {"PYTHONPROFILEIMPORTTIME" "1"})
          asyncio? #(boolean (re-find #"(?m)\|\s*asyncio$" (slurp log)))]

      (try (value! worker "hello" "role" "session" "protocol_version" 1 "limits" {})
           (is (not (asyncio?)) "The hello imported asyncio.")
           (is (loop [n 0]
                 (cond (asyncio?) true
                       (< n 100) (do (Thread/sleep 20) (recur (inc n)))
                       :else false))
               "The idle worker did not import asyncio.")
           (value! worker "stop")
           (finally (.destroyForcibly process)
                    (.close channel)
                    (Files/deleteIfExists (Path/of (:socket-path worker) (make-array String 0)))
                    (.delete log))))))

(defn- read-message!
  [worker]
  (when-let [line (.readLine ^BufferedReader (:reader worker))]
    (json/read-str line)))

(defn- exercise-call-interrupt!
  "Drive a targeted interrupt while a host request from the call is pending."
  [worker session op kind code expected & [host-value]]
  (let [run-id
        (swap! (:sequence worker) inc)

        interrupt-id
        (swap! (:sequence worker) inc)

        call
        (str "call-" run-id)

        request
        (future (send! worker {"op" op "id" run-id "session" session "call" call "code" code})
                (let [host (read-message! worker)]
                  (when-not (= "host" (get host "op"))
                    (throw (ex-info "expected the call's host request" {:received host})))
                  (send! worker
                         (cond-> {"op" "interrupt" "id" interrupt-id "session" session "call" call}
                           kind
                           (assoc "kind" kind)))
                  (let [interrupted (read-message! worker)]
                    (send! worker
                           (if host-value
                             {"id" (get host "id") "value" host-value}
                             {"id" (get host "id") "error" "interrupted by host"}))
                    (let [run (when-not host-value (read-message! worker))
                          next-id (if host-value run-id (swap! (:sequence worker) inc))]

                      (when-not host-value
                        (send! worker
                               {"op" "run_block"
                                "id" next-id
                                "session" session
                                "call" call
                                "code" "print(ready())"}))
                      (let [next-host (read-message! worker)]
                        (when-not (= ["host" call] [(get next-host "op") (get next-host "call")])
                          (throw (ex-info "expected another host request"
                                          {:received next-host :log (slurp (:log worker))})))
                        (send! worker {"id" (get next-host "id") "value" "{\"value\":\"ok\"}"})
                        (let [next-run (read-message! worker)]
                          [host interrupted (or run next-run) next-id next-run]))))))

        result
        (deref request 10000 ::timeout)]

    (when (= ::timeout result)
      (.destroyForcibly ^Process (:process worker))
      (throw (ex-info "call interrupt or next block did not settle"
                      {:kind kind :log (slurp (:log worker))})))
    (let [[host interrupted run next-id next-run] result]
      (is (= call (get host "call")))
      (is (= {"id" interrupt-id "value" true} interrupted))
      (is (= run-id (get run "id")))
      (is (= expected
             (if (= "run_block" op)
               (some-> (get run "value")
                       json/read-str)
               (get run "error"))))
      (is (= next-id (get next-run "id")))
      (is (= {"stdout" "ok\n" "error" nil}
             (some-> (get next-run "value")
                     json/read-str))))))

(defn- exercise-concurrent-output!
  "Check that two calls keep their own output while they overlap."
  [worker session]
  (let [first-id
        (swap! (:sequence worker) inc)

        second-id
        (swap! (:sequence worker) inc)

        run-block
        (fn [id code]
          (send! worker
                 {"op" "run_block" "id" id "session" session "call" (str "output-" id) "code" code})
          (read-message! worker))

        release
        (fn [host]
          (send! worker {"id" (get host "id") "value" "{\"value\":null}"})
          (read-message! worker))

        request
        (future
          (let [first-host
                (run-block
                  first-id
                  "import sys\nprint('first out')\nready()\nprint('first err', file=sys.stderr)")

                second-host
                (run-block
                  second-id
                  "import sys\nprint('second err', file=sys.stderr)\nready()\nprint('second out')")]

            [(release first-host) (release second-host)]))

        result
        (deref request 10000 ::timeout)]

    (when (= ::timeout result)
      (.destroyForcibly ^Process (:process worker))
      (throw (ex-info "overlapping calls did not settle" {})))
    (let [[first-run second-run] result]
      (is (= first-id (get first-run "id")))
      (is (= second-id (get second-run "id")))
      (is (= {"stdout" "first out\nfirst err\n" "error" nil}
             (some-> (get first-run "value")
                     json/read-str)))
      (is (= {"stdout" "second err\nsecond out\n" "error" nil}
             (some-> (get second-run "value")
                     json/read-str))))))

(defn- exercise-pool-call!
  "The native pool keeps the caller's identity even while callbacks overlap."
  [worker session]
  (let [id
        (swap! (:sequence worker) inc)

        call
        (str "pool-" id)

        request
        (future (send! worker
                       {"op" "run"
                        "id" id
                        "session" session
                        "call" call
                        "code"
                        "from _vis_host import par\npar([lambda: ready(1), lambda: ready(2)])"})
                (let [asks [(read-message! worker) (read-message! worker)]]
                  (doseq [ask asks]
                    (send! worker {"id" (get ask "id") "value" "{\"value\":42}"}))
                  [asks (read-message! worker)]))

        result
        (deref request 10000 ::timeout)]

    (when (= ::timeout result)
      (.destroyForcibly ^Process (:process worker))
      (throw (ex-info "native pool callbacks did not settle" {:log (slurp (:log worker))})))
    (let [[asks reply] result]
      (is (= [["host" session call] ["host" session call]]
             (mapv #(mapv % ["op" "session" "call"]) asks)))
      (is (= id (get reply "id")))
      (is (= [42 42]
             (some-> (get reply "value")
                     json/read-str))))))

(defn- exercise!
  "The whole drive, against whatever `argv` starts."
  [argv]
  (let [source-dir
        (harness/temp-dir "vis-worker-source")

        _
        (spit (str source-dir "/worker_host_fixture.py") "value = 73
")

        root
        (harness/temp-dir "vis-worker-root")

        worker
        (start! (fn [socket home]
                  (conj (vec (argv socket home)) source-dir)))

        session
        "worker-test"]

    (try
      (testing "the interpreter answers over the wire"
        (value! worker "install_runtime" "session" session)
        (is (= runtime/version
               (value! worker "eval" "session" session "code" "VIS_PYTHON_RUNTIME_VERSION")))
        (is (= "2" (value! worker "run" "session" session "code" "1 + 1"))))
      (testing "the install loads no network or package metadata module"
        (is (= "[]"
               (value! worker
                       "eval"
                       "session" session
                       "code" (str "str([m for m in ('urllib.request', 'ssl', 'importlib.metadata')"
                                   " if m in __import__('sys').modules])"))))
        (is (= (str "vis-python/" runtime/version)
               (value! worker
                       "eval"
                       "session" session
                       "code" (str "dict(__import__('urllib.request').request"
                                   ".build_opener().addheaders)['User-agent']")))
            "the first import of urllib.request names the runtime"))
      ;; Vis #199: native and JVM workers must expose CPython, not their host launcher.
      (testing "executable identity names the bundled interpreter"
        (let [executable
              (value! worker "eval" "session" session "code" "__import__('sys').executable")]
          (is (= (com.blockether.vispython.Locations/pythonExecutable
                   (com.blockether.vispython.Locations/pythonHome (:path
                                                                    (runtime/resolve-library))))
                 executable))
          (is (= executable
                 (value! worker
                         "eval"
                         "session" session
                         "code" "__import__('sys')._base_executable")))))
      (testing "a trusted worker re-executes CPython with -c and -m"
        (value! worker "trust" "session" session "code" "1")
        (try (doseq [args ["['-c', 'print(123)']" "['-m', 'json.tool']"]]
               (is (= [0 "123\n" ""]
                      (json/read-str
                        (value! worker
                                "run"
                                "session" session
                                "code"
                                (str "import os, subprocess, sys\n"
                                     "child = subprocess.run([sys.executable] + "
                                     args
                                     ", input='123', capture_output=True, text=True, timeout=15, "
                                     "env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))\n"
                                     "[child.returncode, child.stdout, child.stderr]"))))))
             (finally (value! worker "trust" "session" session "code" "0"))))
      (testing "targeted interruption defaults to KeyboardInterrupt and accepts cancel"
        (value! worker "install_sync_tool" "session" session "code" "ready")
        (exercise-call-interrupt! worker
                                  session
                                  "run_block" nil
                                  "try:\n    ready()\nfinally:\n    print('cleanup')"
                                  {"stdout" "cleanup\n" "error" "KeyboardInterrupt"})
        (exercise-call-interrupt! worker
                                  session
                                  "run_block"
                                  "cancel"
                                  (str "from importlib import import_module\n" "try:\n    ready()\n"
                                       "except import_module('asyncio').CancelledError:\n"
                                       "    print('caught cancellation')")
                                  {"stdout" "caught cancellation\n" "error" nil})
        (doseq [op ["exec" "eval"]]
          (exercise-call-interrupt! worker
                                    session
                                    op
                                    nil
                                    "ready()"
                                    "vis-python: KeyboardInterrupt")))
      (testing "an interrupt discards an oversized reply before the same block calls again"
        (exercise-call-interrupt!
          worker
          session
          "run_block"
          nil
          "try:\n    ready()\nexcept KeyboardInterrupt:\n    pass\nprint(ready())"
          {"stdout" "ok\n" "error" nil}
          (json/write-str {"value" (str/join (repeat 200000 "x"))})))
      (testing "native pool callbacks carry their caller's exact id"
        (exercise-pool-call! worker session))
      (testing "overlapping calls cannot write to each other's output"
        (exercise-concurrent-output! worker session))
      (testing "local async and host calls need no network capability"
        (value! worker "network" "session" session "code" "{\"enabled\":false}"))
      (testing "host source directories are installed before serving interpreter requests"
        (value! worker "exec" "session" session "code" "import worker_host_fixture")
        (is (= "73"
               (value! worker "eval" "session" session "code" "str(worker_host_fixture.value)"))))
      (testing "a block reaches a host tool through the parent, and its answer comes back"
        (swap! (:tools worker) assoc
          "echo"
          (fn [args]
            (str "<" (first args) ">")))
        (value! worker "install_tool" "session" session "code" "echo")
        (let [answer
              (json/read-str
                (value! worker "run_block" "session" session "code" "print(await echo('hi'))"))]
          (is (nil? (get answer "error")) (str (get answer "error")))
          (is (= "<hi>" (str/trim (str (get answer "stdout")))))))
      (testing "an async host call sends one request and cancellation sends only a control event"
        (let
          [driver
           (fn [code]
             (let [id (swap! (:sequence worker) inc)]
               (send! worker
                      {"op" "run_block" "session" session "id" id "call" (str id) "code" code})
               id))

           begin
           (str
             "from vis_runtime import host_call\nimport json\n"
             "req = host_call('__vis_rpc_start__', json.dumps({'tool': 'echo', 'payload': '{\"args\":[\"async\"]}'}))\n")

           success
           (driver (str begin
                        "reply = ''\nwhile not reply:\n" "    await asyncio.sleep(0.01)\n"
                        "    reply = host_call('__vis_rpc_take__', req)\n" "print(reply)"))

           host
           (read-message! worker)]

          (is (= ["host" "echo" (str success)] (mapv host ["op" "tool" "call"])))
          (send! worker {"id" (get host "id") "value" "ready"})
          (let [reply (read-message! worker)]
            (is (= success (get reply "id")))
            (is (= "ready\n" (get (json/read-str (get reply "value")) "stdout"))))
          (let [cancel
                (driver (str begin
                             "await asyncio.sleep(0.10)\n"
                             "assert host_call('__vis_rpc_cancel__', req) == ''"))

                request
                (read-message! worker)

                messages
                (repeatedly 2 #(read-message! worker))

                by-event
                (group-by #(contains? % "event") messages)

                event
                (first (get by-event true))

                reply
                (first (get by-event false))]

            (is (= "echo" (get request "tool")))
            (is (= {"event" "host_cancel" "id" (get request "id")} event))
            (is (= cancel (get reply "id")))
            (is (nil? (get (json/read-str (get reply "value")) "error"))))))
      (testing "directory exhaustion returns partial results across the worker wire (Vis #279)"
        (value! worker
                "exec"
                "session" session
                "code" (str "import os, pathlib\n"
                            "scan_root = pathlib.Path(" (pr-str (str root))
                            ") / 'scan-budget'\n"
                            "scan_root.mkdir()\n(scan_root / 'entry').touch()\n"))
        (let [answer
              (json/read-str (value! worker
                                     "run_block"
                                     "session" session
                                     "code" (str "scan_kept = 279\n"
                                                 "for _ in range(10001):\n"
                                                 "    list(scan_root.rglob('*.missing'))")))

              recovered
              (json/read-str (value! worker
                                     "run_block"
                                     "session" session
                                     "code" "print(scan_kept, len(os.listdir(scan_root)))"))]

          (is (nil? (get answer "error")) (pr-str answer))
          (is (str/includes? (str (get answer "stdout"))
                             "[vis] Directory walks stopped after 10000 entries")
              (pr-str answer))
          (is (nil? (get recovered "error")) (pr-str recovered))
          (is (= "279 1\n" (get recovered "stdout")))))
      (testing "a library Future runs on a real asyncio Task beside a host call"
        (value!
          worker
          "exec"
          "session" session
          "code"
          "import asyncio as real_asyncio
async def library_call():
    loop = real_asyncio.get_running_loop()
    assert real_asyncio.current_task() is not None
    future = loop.create_future()
    loop.call_later(0.01, future.set_result, 'library')
    return await future")
        (let [answer (json/read-str (value! worker
                                            "run_block"
                                            "session" session
                                            "code"
                                            "print(await gather(library_call(), echo('host')))"))]
          (is (nil? (get answer "error")) (str (get answer "error")))
          (is (= "['library', '<host>']" (str/trim (str (get answer "stdout")))))))
      (testing "a tool the parent refuses is a catchable failure in the block"
        (let [answer (json/read-str (value! worker
                                            "run_block"
                                            "session" session
                                            "code" (str "try:\n" "    await missing()\n"
                                                        "except Exception as e:\n"
                                                        "    print('caught:', e)")))]
          (is (str/includes? (str (get answer "error") (get answer "stdout")) "missing"))))
      (testing "an op the worker does not know is an error reply, not a dead worker"
        (let [reply (request! worker "levitate" "session" session)]
          (is (str/includes? (str (get reply "error")) "no worker op named levitate"))
          (is (= "3" (value! worker "run" "session" session "code" "1 + 2")))))
      (testing "confinement is the worker's own process state"
        (value! worker
                "confine"
                "session" session
                "code" (json/write-str
                         {"read" [root] "write" [root] "refusal" "not in this worker"}))
        (spit (str root "/inside.txt") "ok")
        (let [inside
              (json/read-str
                (value! worker
                        "run_block"
                        "session" session
                        "code" (str "print(open(" (pr-str (str root "/inside.txt")) ").read())")))

              outside
              (json/read-str
                (value! worker "run_block" "session" session "code" "open('/etc/hosts').read()"))

              process
              (json/read-str (value! worker
                                     "run_block"
                                     "session" session
                                     "code" "__import__('subprocess').run(['true'])"))]

          (is (= "ok" (str/trim (str (get inside "stdout")))))
          (is (str/includes? (str (get outside "error")) "outside the readable roots"))
          (is (str/includes? (str (get process "error")) "not in this worker"))))
      (testing "closing the session and hanging up ends the process cleanly"
        (value! worker "close" "session" session)
        (.close ^SocketChannel (:channel worker))
        (is (.waitFor ^Process (:process worker) 30 TimeUnit/SECONDS)
            (str "the worker outlived its parent: " (slurp (:log worker))))
        (is (zero? (.exitValue ^Process (:process worker))) (slurp (:log worker))))
      (finally (.destroyForcibly ^Process (:process worker))
               (.close ^SocketChannel (:channel worker))
               (.waitFor ^Process (:process worker) 5 TimeUnit/SECONDS)
               (Files/deleteIfExists (Path/of (:socket-path worker) (make-array String 0)))
               (.delete ^File (:log worker))))))

(defn- exercise-editable!
  "The same source import and reload through JVM and native worker boundaries."
  [argv]
  (let [fixture
        (atom nil)

        worker
        (start! (fn [socket home]
                  (let [packages
                        (doto (io/file home ".vis/python/packages") .mkdirs)

                        source
                        (doto (io/file home "project/src") .mkdirs)

                        module
                        (io/file source "vis_editable_worker.py")]

                    (spit module "VALUE = 41\n")
                    (spit (io/file packages "fixture.pth") (str source "\n"))
                    (reset! fixture {:home home :packages packages :module module})
                    (argv socket home))))

        {:keys [home packages module]}
        @fixture

        session
        "editable-worker"]

    (try (value! worker
                 "confine"
                 "session" session
                 "code" (json/write-str
                          {"read" [home] "write" [home] "refusal" "fixture roots only"}))
         (value! worker "install_runtime" "session" session)
         (is (= "41"
                (value! worker
                        "eval"
                        "session" session
                        "code" "str(__import__('vis_editable_worker').VALUE)")))
         (is (= (str module)
                (value! worker
                        "eval"
                        "session" session
                        "code" "__import__('vis_editable_worker').__file__")))
         (let [mtime (.lastModified ^File module)]
           (spit module "VALUE = 42\n")
           (.setLastModified ^File module mtime))
         (value! worker
                 "exec"
                 "session" session
                 "code" (str "import package_paths; package_paths.refresh("
                             (pr-str (str packages))
                             ", reload=True)"))
         (is (= "42"
                (value! worker
                        "eval"
                        "session" session
                        "code" "str(__import__('vis_editable_worker').VALUE)")))
         (finally (.close ^SocketChannel (:channel worker))
                  (when-not (.waitFor ^Process (:process worker) 5 TimeUnit/SECONDS)
                    (.destroyForcibly ^Process (:process worker)))
                  (.delete ^File (:log worker))
                  (doseq [file (reverse (file-seq (io/file home)))]
                    (io/delete-file file true))))))

(harness/defbuilt-test editable-worker-class-test (exercise-editable! jvm-argv))

(harness/defbuilt-test editable-worker-native-test
                       (if-let [argv (image-argv)]
                         (exercise-editable! argv)
                         (println
                           "SKIP editable-worker-native-test - run clojure -T:build worker-image")))

(harness/defbuilt-test worker-class-on-a-jvm-test (exercise! jvm-argv))

(harness/defbuilt-test worker-native-image-test
                       (if-let [argv (image-argv)]
                         (exercise! argv)
                         (println "SKIP worker-native-image-test - no"
                                  Worker/EXECUTABLE
                                  "beside the cdylib, run `clojure -T:build worker-image`")))

(harness/defbuilt-test
  cold-read-only-sources-worker-test
  (if-let [argv (image-argv)]
    (let [cold-home (harness/temp-dir "vis-worker-cold-sources")
          roots (vec (com.blockether.vispython.Sources/roots))
          worker (start! (fn [socket home]
                           (into [(first (argv socket home)) (str "-Duser.home=" cold-home) socket
                                  "--resolved-sources"]
                                 roots)))]

      (try (value! worker
                   "confine"
                   "session" "cold"
                   "code" (json/write-str {"read" (conj roots cold-home)
                                           "write" [(:home worker)]
                                           "refusal" "fixture roots only"}))
           (value! worker "install_runtime" "session" "cold")
           (is (= "42" (value! worker "eval" "session" "cold" "code" "str(6 * 7)")))
           (is (not (.exists (io/file cold-home ".vis/python/sources")))
               "A confined worker must not extract sources into the host cache")
           (is (some? (get (request! worker
                                     "exec"
                                     "session" "cold"
                                     "code" (str "open("
                                                 (pr-str (str cold-home "/denied"))
                                                 ", 'w').close()"))
                           "error"))
               "The cold home remains read-only")
           (finally (.destroyForcibly ^Process (:process worker))
                    (.close ^SocketChannel (:channel worker))
                    (.waitFor ^Process (:process worker) 5 TimeUnit/SECONDS)
                    (.delete ^File (:log worker)))))
    (println "SKIP cold-read-only-sources-worker-test - run clojure -T:build worker-image")))

(defn- exercise-tls!
  [argv]
  ;; Vis #185: compatibility changes only STRICT, for every ssl context factory.
  (doseq [strict [nil "true" "false"]]
    (let [worker (start! argv (if strict {"VIS_PYTHON_TLS_STRICT" strict} {}))]
      (try
        (value!
          worker
          "exec"
          "session" "tls"
          "code"
          (str
            "import ssl
"
            "contexts = [ssl.create_default_context(), ssl._create_default_https_context()]
"
            "custom = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
"
            "custom.verify_flags |= ssl.VERIFY_X509_STRICT | ssl.VERIFY_CRL_CHECK_LEAF | (1 << 30)
"
            "contexts.append(custom)
"
            "assert all(c.verify_mode == ssl.CERT_REQUIRED and c.check_hostname for c in contexts)
"
            "assert custom.verify_flags & (1 << 30)
assert custom.verify_flags & ssl.VERIFY_CRL_CHECK_LEAF
"))
        (is (= (if (= "false" strict) "[False, False, False]" "[True, True, True]")
               (value! worker
                       "eval"
                       "session" "tls"
                       "code"
                       "str([bool(c.verify_flags & ssl.VERIFY_X509_STRICT) for c in contexts])")))
        (is (= "True"
               (value! worker
                       "eval"
                       "session" "tls"
                       "code" "str(all(isinstance(c, ssl.SSLContext) for c in contexts))")))
        ;; Vis #383: an in-process host applies its configuration after startup.
        (value!
          worker
          "exec"
          "session" "tls"
          "code"
          (str
            "import tls_policy
"
            "def strict():
"
            "    return bool(ssl.create_default_context().verify_flags & ssl.VERIFY_X509_STRICT)
"
            "seen = []
"
            "for value in [True, False, False, True]:
"
            "    tls_policy.configure(value)
"
            "    seen.append(strict())
"
            "try:
"
            "    tls_policy.configure('false')
"
            "except TypeError:
"
            "    seen.append('TypeError')
"))
        (is (= "[True, False, False, True, 'TypeError', True]"
               (value! worker "eval" "session" "tls" "code" "str(seen + [strict()])")))
        (finally (.close ^SocketChannel (:channel worker))
                 (when-not (.waitFor ^Process (:process worker) 5 TimeUnit/SECONDS)
                   (.destroyForcibly ^Process (:process worker)))
                 (.delete ^File (:log worker)))))))

(harness/defbuilt-test tls-worker-class-test (exercise-tls! jvm-argv))

(harness/defbuilt-test tls-worker-native-test
                       (if-let [argv (image-argv)]
                         (exercise-tls! argv)
                         (println
                           "SKIP tls-worker-native-test - run clojure -T:build worker-image")))

(defn- bounded-stack-request!
  [worker op & fields]
  (let [reply (future (apply request! worker op fields))]
    (try (let [answer (deref reply 3000 ::timeout)]
           (when (= ::timeout answer)
             (.destroyForcibly ^Process (:process worker))
             (throw (ex-info "stack diagnostic control did not reply" {:op op})))
           (is (nil? (get answer "error")) (str op " failed: " (get answer "error")))
           (get answer "value"))
         (finally (future-cancel reply)))))

(defn- exercise-stack-diagnostics!
  [argv]
  (let [home
        (harness/temp-dir "vis-stack-artifact")

        work
        (harness/temp-dir "vis-stack-work")

        worker
        (start! argv)

        artifact
        (io/file home "python-stacks.log")

        trigger
        (io/file work "trigger")

        entered
        (io/file work "entered")

        session
        "stack_diagnostics"]

    (try
      (if (str/starts-with? (Native/platform) "windows-")
        (is (= {"status" "unavailable" "reason" "unsupported-build"}
               (bounded-stack-request! worker "dump_stacks")))
        (do
          (is (= {"status" "unavailable" "reason" "not-configured"}
                 (bounded-stack-request! worker "dump_stacks")))
          (is (= {"status" "unavailable" "reason" "absolute-path-required"}
                 (bounded-stack-request! worker "stack_diagnostics" "code" "relative.log")))
          (spit artifact "existing file stays intact")
          (is (= {"status" "unavailable" "reason" "open-failed"}
                 (bounded-stack-request! worker "stack_diagnostics" "code" (str artifact))))
          (is (= "existing file stays intact" (slurp artifact)))
          (io/delete-file artifact)
          (is (= {"status" "ready"}
                 (bounded-stack-request! worker "stack_diagnostics" "code" (str artifact))))
          (is (= "rw-------"
                 (java.nio.file.attribute.PosixFilePermissions/toString
                   (Files/getPosixFilePermissions (.toPath artifact)
                                                  (make-array java.nio.file.LinkOption 0)))))
          (is (zero? (.length artifact)) "healthy setup emits no stack content")
          (is (= {"status" "unavailable" "reason" "already-configured"}
                 (bounded-stack-request! worker "stack_diagnostics" "code" (str artifact))))
          (is (= {"status" "written"} (bounded-stack-request! worker "dump_stacks")))
          (is (= {"status" "unavailable" "reason" "not-configured"}
                 (bounded-stack-request! worker "stack_diagnostics" "code" "")))
          (is (= {"status" "unavailable" "reason" "not-configured"}
                 (bounded-stack-request! worker "dump_stacks")))
          (io/delete-file artifact)
          (is (= {"status" "ready"}
                 (bounded-stack-request! worker "stack_diagnostics" "code" (str artifact))))
          (value!
            worker
            "exec"
            "session" session
            "code"
            "import threading, time
stop_churn = threading.Event()
def churn_threads():
    while not stop_churn.is_set():
        t = threading.Thread(target=lambda: None)
        t.start()
        t.join()
churn = threading.Thread(target=churn_threads, daemon=True)
churn.start()")
          (dotimes [_ 30]
            (is (= {"status" "written"} (bounded-stack-request! worker "dump_stacks"))))
          (value! worker "exec" "session" session "code" "stop_churn.set()
churn.join()")
          (value! worker
                  "confine"
                  "code"
                  (json/write-str {"read" [work] "write" [work] "refusal" "fixture policy"}))
          (is (= {"status" "unavailable" "reason" "already-confined"}
                 (bounded-stack-request! worker
                                         "stack_diagnostics"
                                         "code"
                                         (str (io/file home "late.log")))))
          (is (string? (get (request! worker
                                      "exec"
                                      "session" session
                                      "code" (str "open(" (pr-str (str artifact)) ", 'w')"))
                            "error"))
              "opening the diagnostic file grants no guest filesystem access")
          (value! worker
                  "exec"
                  "session" session
                  "code" (str "import os, faulthandler, signal
"
                              "faulthandler.disable()
"
                              "signal_available = hasattr(signal, 'SIGUSR1')
"
                              "if signal_available: faulthandler.unregister(signal.SIGUSR1)
"
                              "def occupy_guest():
"
                              "    private_local = 'STACK_PRIVATE_LOCAL_SENTINEL'
"
                              "    while not os.path.exists("
                              (pr-str (str trigger))
                              "):
"
                              "        time.sleep(0.005)
"
                              "    with open("
                              (pr-str (str entered))
                              ", 'w') as marker:
"
                              "        marker.write('entered')
"
                              "    sum(range(10**18))
"
                              "threading.Thread(target=occupy_guest, daemon=True).start()"))
          (spit trigger "go")
          (loop [attempt 0]
            (when (and (not (.exists entered)) (< attempt 200))
              (Thread/sleep 5)
              (recur (inc attempt))))
          (is (.exists entered) "the background C loop was entered after exec replied")
          (is (= {"status" "written"} (bounded-stack-request! worker "dump_stacks")))
          (let [text (slurp artifact)]
            (is (str/includes? text "occupy_guest") "stack is present before worker termination")
            (is (str/includes? text "defined line"))
            (is (not (str/includes? text "STACK_PRIVATE_LOCAL_SENTINEL"))))
          (is (.isAlive ^Process (:process worker)) "capture does not kill a GIL-held worker")
          (is (= {"status" "written"} (bounded-stack-request! worker "dump_stacks")))
          (is (< (.length artifact) 65536) "repeated capture replaces the bounded artifact")))
      (finally (.close ^SocketChannel (:channel worker))
               (.destroyForcibly ^Process (:process worker))
               (.waitFor ^Process (:process worker) 5 TimeUnit/SECONDS)
               (.delete ^File (:log worker))
               (doseq [dir
                       [home work (:home worker)]

                       file
                       (reverse (file-seq (io/file dir)))]

                 (io/delete-file file true))))))

(harness/defbuilt-test stack-diagnostics-worker-class-test (exercise-stack-diagnostics! jvm-argv))

(harness/defbuilt-test
  stack-diagnostics-worker-native-test
  (if-let [argv (image-argv)]
    (exercise-stack-diagnostics! argv)
    (println "SKIP stack-diagnostics-worker-native-test - run clojure -T:build worker-image")))

(defn- exercise-stack-descriptor!
  [argv]
  (let [home
        (harness/temp-dir "vis-stack-descriptor")

        artifact
        (io/file home "stacks.log")

        replacement
        (io/file home "replacement.txt")

        worker
        (start! argv)]

    (try (spit replacement "replacement must survive")
         (is (= {"status" "ready"}
                (bounded-stack-request! worker "stack_diagnostics" "code" (str artifact))))
         (value! worker
                 "exec"
                 "session" "descriptor"
                 "code"
                 (str "import os
"
                      "wanted = os.stat("
                      (pr-str (str artifact))
                      ").st_ino
"
                      "diagnostic_fd = None
"
                      "for candidate in range(3, 256):
"
                      "    try:
"
                      "        if os.fstat(candidate).st_ino == wanted: diagnostic_fd = candidate
"
                      "    except OSError: pass
"
                      "assert diagnostic_fd is not None
"))
         (value! worker
                 "confine"
                 "code"
                 (json/write-str {"read" [home] "write" [home] "refusal" "fixture policy"}))
         (value! worker
                 "exec"
                 "session" "descriptor"
                 "code" (str "os.close(diagnostic_fd)
"
                             "replacement_fd = os.open("
                             (pr-str (str replacement))
                             ", os.O_RDWR)
"
                             "os.dup2(replacement_fd, diagnostic_fd)
"))
         (is (= {"status" "unavailable" "reason" "descriptor-replaced"}
                (bounded-stack-request! worker "dump_stacks")))
         (is (= {"status" "unavailable" "reason" "not-configured"}
                (bounded-stack-request! worker "stack_diagnostics" "code" "")))
         (is (= "True"
                (value! worker
                        "eval"
                        "session" "descriptor"
                        "code"
                        "os.fstat(diagnostic_fd).st_ino == os.fstat(replacement_fd).st_ino")))
         (is (= "replacement must survive" (slurp replacement)))
         (finally (.close ^SocketChannel (:channel worker))
                  (.destroyForcibly ^Process (:process worker))
                  (.waitFor ^Process (:process worker) 5 TimeUnit/SECONDS)
                  (.delete ^File (:log worker))
                  (doseq [dir
                          [home (:home worker)]

                          file
                          (reverse (file-seq (io/file dir)))]

                    (io/delete-file file true))))))

(harness/defbuilt-test stack-descriptor-worker-class-test
                       (when-not (str/starts-with? (Native/platform) "windows-")
                         (exercise-stack-descriptor! jvm-argv)))

(harness/defbuilt-test
  stack-descriptor-worker-native-test
  (when-not (str/starts-with? (Native/platform) "windows-")
    (if-let [argv (image-argv)]
      (exercise-stack-descriptor! argv)
      (println "SKIP stack-descriptor-worker-native-test - run clojure -T:build worker-image"))))
