(ns com.blockether.vis-python-runtime.sdk-resources-test
  (:require [clojure.java.io :as io]
            [clojure.test :refer [deftest is]]))

(deftest sdk-resources
  (is (= (slurp "sdk/pyproject.toml") (slurp (io/resource "vis-sdk/project.toml"))))
  (is (= (slurp "resources/vis-host-python/ls.py")
         (slurp (io/resource "vis-host-python/ls.py"))))
  (let [path "blockether/vis/__init__.py"]
    (is (= (slurp (io/resource path))
           (slurp (io/resource (str "vis-session-package/sdk/" path)))))))
