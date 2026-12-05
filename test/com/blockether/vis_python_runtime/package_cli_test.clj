(ns com.blockether.vis-python-runtime.package-cli-test
  (:require [clojure.data.json :as json]
            [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :refer [is]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :refer [defbuilt-test]])
  (:import [com.blockether.vispython Native]))

(defbuilt-test
  package-cli-test
  (let [windows?
        (str/starts-with? (Native/platform) "windows-")

        executable
        (io/file (runtime/resolve-python-home) (if windows? "python.exe" "bin/python3.14"))

        descriptor
        (json/read-str (slurp (io/resource "vis-session-package/vis-runtime.json")))

        operation
        (get-in descriptor ["cli" "operation"])

        peer
        (io/file (io/resource "vis-session-package/vis_extension_peer.py"))

        command
        [(str executable) "-I" "-B"]

        version
        (:out (apply shell/sh (conj command "--version")))

        run
        (fn [args]
          (apply shell/sh (into (conj command (str peer) operation) args)))]

    (is (re-matches #"Python .+\r?\n" version))
    (doseq [args [["-V"] ["--version"]
                  ["--shared" "--env" "-V" "--no-env" "--env=X=1" "--no-network" "--version"
                   "ignored"]]]
      (is (= {:exit 0 :out version :err ""} (run args))))
    (is (= {"stdin" true "cwd" "read_write"} (get-in descriptor ["cli" "grants"])))
    (let [{:keys [exit out err]}
          (run ["-c" "import sys; print(sys.argv[1]); print('err', file=sys.stderr); sys.exit(17)"
                "--version"])]
      (is (= 17 exit))
      (is (re-matches #"--version\r?\n" out))
      (is (re-matches #"err\r?\n" err)))
    (doseq [[args message] [[["--env" "--version"] "Use the legacy alias for these options."]
                            [["uv" "--version"] "Use the legacy alias to run uv."]]]
      (let [{:keys [exit out err]} (run args)]
        (is (= 2 exit))
        (is (= "" out))
        (is (= message (str/trim-newline err)))))))
