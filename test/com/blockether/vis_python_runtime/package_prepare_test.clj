(ns com.blockether.vis-python-runtime.package-prepare-test
  (:require [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :refer [is]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :refer [defbuilt-test]])
  (:import [com.blockether.vispython Native]))

(defbuilt-test
  package-prepare-test
  (let [windows?
        (str/starts-with? (Native/platform) "windows-")

        executable
        (io/file (runtime/resolve-python-home) (if windows? "python.exe" "bin/python3.14"))

        peer
        (io/file (io/resource "vis-session-package/vis_extension_peer.py"))

        {:keys [exit out err]}
        (shell/sh (str executable) "-I" "-B" "test/package_prepare_test.py" (str peer) "-v")]

    (is (zero? exit) (str out err))))
