(ns com.blockether.vis-python-runtime.extension-peer-test
  (:require [clojure.data.json :as json]
            [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :refer [is]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :refer [defbuilt-test temp-dir]])
  (:import [com.blockether.vispython Native]
           [java.io BufferedReader Writer]
           [java.net StandardProtocolFamily UnixDomainSocketAddress]
           [java.nio.channels Channels ServerSocketChannel SocketChannel]
           [java.util.concurrent TimeUnit]))

(set! *warn-on-reflection* true)

(defn- package-tool!
  [argv operation request]
  (let [{:keys [exit out err]} (apply shell/sh
                                 (concat argv [operation :in (json/write-str request)]))]
    (is (zero? exit) err)
    (json/read-str out)))

(defn- send-frame!
  [^Writer output frame]
  (.write output (str (json/write-str frame) "\n"))
  (.flush output))

(defn- read-frame!
  [^BufferedReader input]
  (json/read-str (.readLine input)))

(defn- exchange!
  ([input output id request]
   (exchange! input
              output
              id
              request
              (fn [frame]
                (throw (ex-info "Unexpected host call" frame)))))
  ([^BufferedReader input ^Writer output id request host-call!]
   (send-frame! output (assoc request "id" id))
   (loop []

     (let [reply (read-frame! input)]
       (if (= "host_call" (get reply "op"))
         (do (send-frame! output {"id" (get reply "id")
                                  "value" (host-call! (dissoc reply "id"))})
             (recur))
         (do (is (= id (get reply "id"))) reply))))))

(defn- with-worker-frames!
  [argv exercise!]
  (let [socket (str "/tmp/vis-ext-test-" (random-uuid))]
    (with-open [server (doto (ServerSocketChannel/open StandardProtocolFamily/UNIX)
                         (.bind (UnixDomainSocketAddress/of socket)))]
      (let [builder (doto (ProcessBuilder. ^java.util.List (conj argv "worker" socket))
                      (.redirectError java.lang.ProcessBuilder$Redirect/INHERIT))
            _ (.put (.environment builder)
                    "VIS_HOST_BUILD"
                    (json/write-str
                      {"version" "1.2.3" "revision" "test-sha" "sdk_version" "1.2.4.dev1"}))
            _ (.put (.environment builder) "VIS_HOME" "process-home")
            child (.start builder)
            job (future
                  (with-open [^SocketChannel channel (.accept server)
                              in (io/reader (Channels/newInputStream channel) :encoding "UTF-8")
                              out (io/writer (Channels/newOutputStream channel) :encoding "UTF-8")]

                    (let [send! (partial exchange! in out)]
                      (is (= {"protocol_version" 1
                              "capabilities" ["call_owned_input" "call_owned_bus" "discover"
                                              "input_validators" "view_events" "packages"]}
                             (get (send! 1
                                         {"op" "hello"
                                          "role" "extension"
                                          "protocol_version" 1
                                          "limits" {"settings" {"tls_strict" false}}})
                                  "value")))
                      (exercise! send! (partial send-frame! out) (partial read-frame! in))
                      (is (= {"id" 9 "value" nil} (send! 9 {"op" "stop"}))))))]

        (try (is (not= ::timeout (deref job 10000 ::timeout)))
             (is (.waitFor child 5 TimeUnit/SECONDS))
             (is (zero? (.exitValue child)))
             (finally (when (.isAlive child) (.destroyForcibly child))
                      (future-cancel job)
                      (io/delete-file socket true)))))))

(defn- with-worker!
  [argv exercise!]
  (with-worker-frames! argv (fn [send! _write! _read!] (exercise! send!))))

(defn- plain-tool-test!
  [argv request]
  (with-worker!
    argv
    (fn [send!]
      (let [call
            {"op" "call" "kind" "tool" "target" "greet" "arguments" {"name" "Ada" "suffix" "."}}]
        (is (= {"bound" ["greet"]} (get (send! 2 (assoc request "op" "bind")) "value")))
        (is (= {"code" "extension-error" "message" "Browser missing"}
               (get (send! 3 (assoc call "arguments" {"name" "missing"})) "error")))
        (is (= "unknown-target" (get-in (send! 4 (assoc call "target" "hidden")) ["error" "code"])))
        (is (= "Hello, Ada!" (get (send! 5 (assoc call "arguments" {"name" "Ada"})) "value")))
        (is (= "extension-error"
               (get-in (send! 6 (assoc call "arguments" {"name" "Ada" "extra" 1}))
                       ["error" "code"])))))))

(defn- shared-package-test!
  [argv request entry]
  (spit entry
        (str "import os\n"
             "def greet(person, /, *, suffix='!'):\n"
             "    return [os.getpid(), os.environ['VIS_PACKAGE_LABEL'], person]\n"))
  (with-worker-frames!
    argv
    (fn [send! write! read!]
      (doseq [[id package] [[2 "a"] [3 "b"]]]
        (is (= {"bound" ["greet"]}
               (get (send! id (assoc request "op" "bind" "package" package
                                    "environment" {"VIS_PACKAGE_LABEL" package})) "value"))))
      (doseq [[id package] [[4 "a"] [5 "b"]]]
        (write! {"id" id "op" "call" "call" "same-call" "package" package "kind" "tool"
                 "target" "greet" "arguments" {"name" package}}))
      (let [[a b] (sort-by #(get % "id") [(read!) (read!)])
            [pid-a & fields-a] (get a "value")
            [pid-b & fields-b] (get b "value")]
        (is (pos-int? pid-a))
        (is (= pid-a pid-b))
        (is (= ["a" "a"] fields-a))
        (is (= ["b" "b"] fields-b))))))

(defn- sdk-callback-test!
  [argv request]
  (with-worker! argv
                (fn [send!]
                  (let [call {"op" "call"
                              "kind" "callback"
                              "target" "slash_commands/hello"
                              "arguments" {"args" ["Ada"]}}]
                    (is (= "unsupported" (get-in (send! 2 call) ["error" "code"])))
                    (is (= {"bound" ["slash_commands/hello" "typed"]
                            "prompt" "Use names as strings."
                            "grants" [{"path" (get request "package_dir")
                                       "mode" "read"
                                       "reason" "Read the greeting data."}]}
                           (get (send! 3 (assoc request "op" "bind")) "value")))
                    (is (= "Hello, Ada!" (get (send! 4 call) "value")))
                    ;; A package tool keeps its record, so the session gets an object back.
                    (is (= {"__vis_object__" "Answer" "__vis_attrs__" {"text" "Ada"}}
                           (get (send! 7 (assoc call "kind" "tool" "target" "typed" "arguments" {}))
                                "value")))
                    (is (= "unknown-target"
                           (get-in (send! 5 (assoc call "kind" "tool")) ["error" "code"])))
                    (is (= "unknown-target"
                           (get-in (send! 6 (assoc call "target" "slash_commands/hidden"))
                                   ["error" "code"])))))))

(defn- loose-extension-test!
  [argv root entry]
  (let [source-dir (io/file root "source")]
    (.mkdir source-dir)
    (spit (io/file source-dir "entry.py")
          "raise AssertionError('Do not execute the mutable entry.')")
    (spit (io/file source-dir "sibling.py") "greeting = 'Hi'\n")
    (spit (io/file source-dir "word.txt") "Ada")
    (spit
      entry
      (str
        "from dataclasses import dataclass\n" "from pathlib import Path\n"
        "from blockether.vis import Extension\n" "from sibling import greeting\n"
        "assert Path(__file__).with_name('word.txt').read_text() == 'Ada'\n"
        "assert (VIS_VERSION, VIS_SHA_RELEASE, VIS_PYTHON_SDK_VERSION) == ('1.2.3', 'test-sha', '1.2.4.dev1')\n"
        "assert VIS_PYTHON_RUNTIME_VERSION != 'dev'\n"
        "assert '__vis_registration__' not in globals() and '__vis_host_live__' not in globals()\n"
        "ext = Extension('named-demo', description='A loose extension.', alias='demo', env=['LX2_EXAMPLE'])\n"
        "ext.setting('enabled', label='Enabled', default=False)\n"
        "loads = []\n" "@ext.tool\n"
        "def greet(first=greeting, /, *, name):\n" "    \"Return a greeting.\"\n"
        "    loads.append(name)\n" "    return f'{first} {name} {len(loads)}'\n"
        "@dataclass\nclass Answer:\n    name: str\n    _private: str = 'hidden'\n"
        "@ext.tool\ndef typed() -> Answer:\n    '''Return a typed answer.'''\n    return Answer('Ada')\n"
        "@ext.slash('hello', description='Return a greeting.')\n"
        "def hello(event): return event['args'][0]\n"))
    (let [discover {"op" "discover"
                    "package_dir" (str root)
                    "entry" "entry.py"
                    "source_dir" (str source-dir)}
          declaration (atom nil)]

      (with-worker! argv
                    (fn [send!]
                      (is (= "invalid-entry"
                             (get-in (send! 2 (assoc discover "entry" "../entry.py"))
                                     ["error" "code"])))
                      (let [reply (send! 3 discover)]
                        (is (nil? (get reply "error")) (pr-str reply))
                        (reset! declaration (get-in reply ["value" "declaration"])))
                      (is (= "named-demo" (get @declaration "name")))
                      (is (= {"python" "entry.py"} (get @declaration "implementations")))
                      (is (= ["LX2_EXAMPLE"] (get @declaration "env")))
                      (is (= "enabled" (get-in @declaration ["settings" 0 "id"])))
                      (is (not (empty? (get-in @declaration ["settings" 0 "scopes"]))))))
      (let [bind {"op" "bind"
                  "package_dir" (str root)
                  "implementation" "entry.py"
                  "declaration" @declaration
                  "prepared" {}
                  "origin" "discovered"
                  "source_dir" (str source-dir)}
            call {"op" "call" "kind" "tool" "target" "greet" "arguments" {"name" "Ada"}}]

        (with-worker! argv
                      (fn [send!]
                        (is (= {"bound" ["greet" "slash_commands/hello" "typed"]}
                               (get (send! 2 bind) "value")))
                        (is (= "Hi Ada 1" (get (send! 3 call) "value")))
                        (is (= "Hi Ada 2" (get (send! 4 call) "value")))
                        (is (= {"__vis_object__" "Answer" "__vis_attrs__" {"name" "Ada"}}
                               (get (send! 6
                                           (assoc call
                                             "target" "typed"
                                             "arguments" {}))
                                    "value")))
                        (is (= "Ada"
                               (get (send! 5
                                           {"op" "call"
                                            "kind" "callback"
                                            "target" "slash_commands/hello"
                                            "arguments" {"args" ["Ada"]}})
                                    "value")))))
        (with-worker! argv
                      (fn [send!]
                        (is (= "discovery-changed"
                               (get-in (send! 2 (assoc-in bind ["declaration" "name"] "other"))
                                       ["error" "code"])))))))))

(defn- shared-loose-test!
  [argv root]
  (let [dirs (into {}
                   (for [package ["a" "b"]]
                     (let [dir (io/file root (str "loose-" package))]
                       (.mkdir dir)
                       (spit (io/file dir "entry.py")
                             (str "import os\n" "from blockether.vis import Extension\n"
                                  "label = '" package "'\n"
                                  "ext = Extension('loose-" package "', description='A loose extension.')\n"
                                  "@ext.tool\n" "def where():\n" "    \"Return the worker and module.\"\n"
                                  "    return [os.getpid(), __name__, label]\n"))
                       [package dir])))
        declarations (into {}
                           (for [[package dir] dirs]
                             [package
                              (let [found (atom nil)]
                                (with-worker! argv
                                              (fn [send!]
                                                (reset! found
                                                        (get-in (send! 2 {"op" "discover"
                                                                          "package_dir" (str dir)
                                                                          "entry" "entry.py"})
                                                                ["value" "declaration"]))))
                                @found)]))]
    ;; Two loose extensions share one worker, each in its own lane and module.
    (with-worker-frames!
      argv
      (fn [send! write! read!]
        (doseq [[id package] [[2 "a"] [3 "b"]]]
          (is (= {"bound" ["where"]}
                 (get (send! id {"op" "bind"
                                 "package" package
                                 "package_dir" (str (dirs package))
                                 "implementation" "entry.py"
                                 "declaration" (declarations package)
                                 "prepared" {}
                                 "origin" "discovered"})
                      "value"))))
        (doseq [[id package] [[4 "a"] [5 "b"]]]
          (write! {"id" id "op" "call" "call" (str "call-" package) "package" package
                   "kind" "tool" "target" "where" "arguments" {}}))
        (let [[a b] (sort-by #(get % "id") [(read!) (read!)])
              [pid-a name-a label-a] (get a "value")
              [pid-b name-b label-b] (get b "value")]
          (is (pos-int? pid-a) (pr-str a))
          (is (= pid-a pid-b))
          (is (not= name-a name-b))
          (is (= ["a" "b"] [label-a label-b])))))))

(defn- access-request-test!
  [argv root entry]
  (spit
    entry
    (str
      "import socket, subprocess, sys\n" "from blockether.vis import Extension, access\n"
      "ext = Extension('request-demo', description='Request access.')\n" "@ext.tool\n"
      "def run(which):\n" "    \"Try one operation.\"\n"
      "    if which == 'exec':\n"
      "        subprocess.run(['/nonexistent/vis-lx2-probe', 'private-argument'], env={'PRIVATE': 'value'})\n"
      "    elif which == 'network':\n" "        with socket.socket(socket.AF_INET6) as sock:\n"
      "            sock.connect(('::1', 12345))\n" "    elif which == 'explicit':\n"
      "        access.request('network', 'EXAMPLE.test.:22')\n" "        return 'ready'\n"
      "    elif which == 'bad-endpoint':\n"
      "        access.request('network', 'user@example.test:22/secret')\n"
      "    else:\n"
      "        sys.audit('subprocess.Popen', '/private/bad name', ['private-argument'], None, None)\n"))
  (let [decl
        (atom nil)

        loc
        {"package_dir" (str root)}]

    (with-worker! argv
                  (fn [send!]
                    (reset! decl (get-in (send! 2
                                                (assoc loc
                                                  "op" "discover"
                                                  "entry" "entry.py"))
                                         ["value" "declaration"]))))
    (with-worker!
      argv
      (fn [send!]
        (let [bind
              (assoc loc
                "op" "bind"
                "implementation" "entry.py"
                "origin" "discovered"
                "declaration" @decl
                "prepared" {}
                "access_requests" true)

              call
              {"op" "call" "call" "access-test" "kind" "tool" "target" "run"}

              verdict
              (fn [kind name approved?]
                (fn [frame]
                  (is (= {"op" "host_call"
                          "call" "access-test"
                          "service" "access-request"
                          "payload" {"extension" "request-demo" "kind" kind "name" name}}
                         frame))
                  {"is_approved" approved?}))

              check
              (fn [i which code host-call!]
                (is (= code
                       (get-in (send! i (assoc call "arguments" {"which" which}) host-call!)
                               ["error" "code"]))))]

          (is (= {"bound" ["run"]} (get (send! 2 bind) "value")))
          (check 3 "exec" "access-denied" (verdict "exec" "vis-lx2-probe" false))
          (check 4 "network" "access-denied" (verdict "network" "[::1]:12345" false))
          ;; Protocol approval does not make an executable exist or grant OS access.
          (check 5 "exec" "extension-error" (verdict "exec" "vis-lx2-probe" true))
          (let [unexpected (fn [frame]
                             (throw (ex-info "Malformed identities must not reach the host"
                                             frame)))]
            (check 6 "invalid" "access-denied" unexpected)
            (check 7 "bad-endpoint" "access-denied" unexpected))
          (is (= "ready"
                 (get (send! 8
                             (assoc call "arguments" {"which" "explicit"})
                             (verdict "network" "example.test:22" true))
                      "value"))))))))

(defn- shared-access-test!
  [argv root]
  ;; Two loose extensions with access requests share one worker. An operation of
  ;; one goes to the host as its request; the other extension does not refuse it.
  (let [dirs (into {}
                   (for [package ["a" "b"]]
                     (let [dir (io/file root (str "access-" package))]
                       (.mkdir dir)
                       (spit (io/file dir "entry.py")
                             (str "import sys\n" "from blockether.vis import Extension\n"
                                  "ext = Extension('access-" package "', description='Request access.')\n"
                                  "@ext.tool\n" "def run():\n" "    \"Start one program.\"\n"
                                  "    sys.audit('subprocess.Popen', '/usr/bin/vis-probe', [], None, None)\n"
                                  "    return 'ran'\n"))
                       [package dir])))
        declarations (into {}
                           (for [[package dir] dirs]
                             [package
                              (let [found (atom nil)]
                                (with-worker! argv
                                              (fn [send!]
                                                (reset! found
                                                        (get-in (send! 2 {"op" "discover"
                                                                          "package_dir" (str dir)
                                                                          "entry" "entry.py"})
                                                                ["value" "declaration"]))))
                                @found)]))
        asked (atom [])]
    (with-worker!
      argv
      (fn [send!]
        (doseq [[id package] [[2 "a"] [3 "b"]]]
          (is (= {"bound" ["run"]}
                 (get (send! id {"op" "bind"
                                 "package" package
                                 "package_dir" (str (dirs package))
                                 "implementation" "entry.py"
                                 "declaration" (declarations package)
                                 "prepared" {}
                                 "origin" "discovered"
                                 "access_requests" true})
                      "value"))))
        (doseq [[id package] [[4 "a"] [5 "b"]]]
          (is (= "ran"
                 (get (send! id
                             {"op" "call" "call" (str "call-" package) "package" package
                              "kind" "tool" "target" "run" "arguments" {}}
                             (fn [frame]
                               (swap! asked conj (get-in frame ["payload" "extension"]))
                               {"is_approved" true}))
                      "value"))
              package))
        (is (= ["access-a" "access-b"] @asked))))))

(defn- denied-final-path-test!
  [executable peer root]
  ;; A Windows LPAC jail refuses the final path of a handle in a granted root.
  (let [code
        (str "import sys\n"
             "from pathlib import Path\n" "sys.path.insert(0, sys.argv[1])\n"
             "import vis_extension_dependencies as deps\n" "resolve = Path.resolve\n"
             "def denied(self, strict=False):\n"
             "    if strict: raise PermissionError(5, 'Access is denied.')\n"
             "    return resolve(self)\n" "Path.resolve = denied\n"
             "assert deps.existing(sys.argv[2]) == resolve(Path(sys.argv[2]))\n"
             "try: deps.existing(Path(sys.argv[2]) / 'missing')\n"
             "except FileNotFoundError: pass\n"
             "else: raise AssertionError('A missing path resolved.')\n")

        {:keys [exit err]}
        (shell/sh (str executable)
                  "-I"
                  "-B"
                  "-c"
                  code
                  (str (.getParentFile (io/file peer)))
                  (str root))]

    (is (zero? exit) err)))

(defbuilt-test
  extension-peer-test
  (let [library
        (io/file (:path (runtime/resolve-library)))

        windows?
        (str/starts-with? (Native/platform) "windows-")

        executable
        (io/file (.getParentFile library) "python" (if windows? "python.exe" "bin/python3.14"))

        peer
        (io/file (io/resource "vis-session-package/vis_extension_peer.py"))

        argv
        [(str executable) "-I" "-B" (str peer)]

        root
        (io/file (temp-dir "vis-extension-peer-"))

        entry
        (io/file root "entry.py")

        request
        {"root" (str root)
         "implementation" "entry.py"
         "declaration" {"tools" [{"id" "greet"
                                  "parameters" [{"name" "name" "required" true}
                                                {"name" "suffix"}]}]}}

        tool!
        (partial package-tool! argv)]

    (try (spit entry "raise AssertionError('Do not execute the entry during inspect.')\n")
         (is (seq (get (tool! "inspect" request) "problems")))
         (spit entry
               (str "raise AssertionError('Do not execute the entry during inspect.')\n"
                    "def greet(person, /, *, suffix='!'): return f'Hello, {person}{suffix}'\n"))
         (is (= {"ok" true "problems" []} (tool! "inspect" request)))
         (denied-final-path-test! executable peer root)
         (is (= {"ok" true "paths" ["entry.py"]} (tool! "files" request)))
         (is (= {"ok" true "prepared" {} "artifacts" []}
                (tool! "prepare" (assoc request "snapshot" (str root)))))
         (spit entry
               (str "import ssl\n" "context = ssl.create_default_context()\n"
                    "assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED\n"
                    "assert not context.verify_flags & ssl.VERIFY_X509_STRICT\n"
                    "class Missing(Exception): code = None\n"
                    "def greet(person, /, *, suffix='!'):\n"
                    "    if person == 'missing': raise Missing('Browser missing')\n"
                    "    return f'Hello, {person}{suffix}'\n"
                    "def hidden(): return 'Not declared.'\n"))
         (when-not windows?
           (let [request (assoc request
                           "package_dir" (str root)
                           "prepared" {})]
             (plain-tool-test! argv request)
             (shared-package-test! argv request entry)
             (spit entry
                   (str "from blockether.vis import Extension, errors, state\n"
                        "from pathlib import Path\n"
                        "try: state.get('probe')\n" "except errors.NotBound: pass\n"
                        "else: raise AssertionError('Do not bind host services during load.')\n"
                        "ext = Extension(prompt='Use names as strings.')\n"
                        "ext.grant(Path(__file__).parent, reason='Read the greeting data.')\n"
                        "@ext.slash('hello')\n"
                        "async def hello(event): return f'Hello, {event[\"args\"][0]}!'\n"
                        "def hidden(event): return None\n"
                        "from dataclasses import dataclass\n"
                        "@dataclass\nclass Answer:\n    text: str\n"
                        "@ext.tool\ndef typed() -> Answer:\n    '''Return a typed answer.'''\n"
                        "    return Answer('Ada')\n"))
             (sdk-callback-test! argv
                                 (assoc request
                                   "declaration" {"contract_version" 2
                                                  "name" "vis-greeter"
                                                  "description" "Return a greeting."
                                                  "implementations" {"python" "entry.py"}
                                                  "tools" [{"id" "typed" "doc" "Return a typed answer." "parameters" []
                                                            "result" {"type" "object"
                                                                      "properties" {"text" {"type" "string"}}}}]
                                                  "slash_commands" [{"name" "hello"
                                                                     "handler" "hello"}]}))
             (loose-extension-test! argv root entry)
             (shared-loose-test! argv root)
             (access-request-test! argv root entry)
             (shared-access-test! argv root)))
         (finally (doseq [path (reverse (file-seq root))]
                    (io/delete-file path true))))))
