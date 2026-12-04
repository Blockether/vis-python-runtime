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

(defn- exchange!
  [^BufferedReader input ^Writer output id request]
  (.write output (str (json/write-str (assoc request "id" id)) "\n"))
  (.flush output)
  (let [reply (json/read-str (.readLine input))]
    (is (= id (get reply "id")))
    reply))

(defn- worker-test!
  [argv request]
  (let [socket (str "/tmp/vis-ext-test-" (random-uuid))]
    (with-open [server (doto (ServerSocketChannel/open StandardProtocolFamily/UNIX)
                         (.bind (UnixDomainSocketAddress/of socket)))]
      (let [builder (doto (ProcessBuilder. ^java.util.List (conj argv "worker" socket))
                      (.redirectError java.lang.ProcessBuilder$Redirect/INHERIT))
            child (.start builder)
            job (future
                  (with-open [^SocketChannel channel (.accept server)
                              in (io/reader (Channels/newInputStream channel) :encoding "UTF-8")
                              out (io/writer (Channels/newOutputStream channel) :encoding "UTF-8")]

                    (let [send! (partial exchange! in out)
                          call {"op" "call"
                                "kind" "tool"
                                "target" "greet"
                                "arguments" {"name" "Ada" "suffix" "."}}]

                      (is (= {"protocol_version" 1 "capabilities" []}
                             (get (send! 1 {"op" "hello" "role" "extension" "protocol_version" 1})
                                  "value")))
                      (is (= {"bound" ["greet"]}
                             (get (send! 2 (assoc request "op" "bind")) "value")))
                      (is (= "Hello, Ada." (get (send! 3 call) "value")))
                      (is (= "unknown-target"
                             (get-in (send! 4 (assoc call "target" "hidden")) ["error" "code"])))
                      (is (= "Hello, Ada!"
                             (get (send! 5 (assoc call "arguments" {"name" "Ada"})) "value")))
                      (is (= "extension-error"
                             (get-in (send! 6 (assoc call "arguments" {"name" "Ada" "extra" 1}))
                                     ["error" "code"])))
                      (is (= {"id" 7 "value" nil} (send! 7 {"op" "stop"}))))))]

        (try (is (not= ::timeout (deref job 10000 ::timeout)))
             (is (.waitFor child 5 TimeUnit/SECONDS))
             (is (zero? (.exitValue child)))
             (finally (when (.isAlive child) (.destroyForcibly child))
                      (future-cancel job)
                      (io/delete-file socket true)))))))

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
         (is (= {"ok" true "paths" ["entry.py"]} (tool! "files" request)))
         (is (= {"ok" true "prepared" {} "artifacts" []}
                (tool! "prepare" (assoc request "snapshot" (str root)))))
         (spit entry
               (str "def greet(person, /, *, suffix='!'): return f'Hello, {person}{suffix}'\n"
                    "def hidden(): return 'Not declared.'\n"))
         (when-not windows?
           (worker-test! argv
                         (assoc request
                           "package_dir" (str root)
                           "prepared" {})))
         (finally (doseq [path (reverse (file-seq root))]
                    (io/delete-file path true))))))
