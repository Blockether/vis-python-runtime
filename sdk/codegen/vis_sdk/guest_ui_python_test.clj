(ns vis-sdk.guest-ui-python-test
  (:require [clojure.string :as str]
            [clojure.test :refer [deftest is]]
            [vis-sdk.guest-ui-python :as ui]))

(deftest generated-builders
  (binding [ui/*vis-source* "target/vis-sdk-inputs"]
    (let [paths (set (map #(get % "name") (ui/builders)))
          source (ui/python-source)
          card (first (filter #(str/starts-with? % "_ui_canvas_card(")
                              (str/split source #"(?m)^def ")))]

      (doseq [path (keys (ui/builder-notes))]
        (is (contains? paths path)))
      (is (= 1 (count (re-seq #"`kind`, `url`, and `alt`" card))))
      (is (= source (slurp "sdk/src/blockether/vis/_ui_generated.py"))))))
