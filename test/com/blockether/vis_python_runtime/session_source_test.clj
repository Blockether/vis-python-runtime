(ns com.blockether.vis-python-runtime.session-source-test
  (:require [clojure.data.json :as json]
            [clojure.test :refer [is use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

(defn- check
  [session source]
  (harness/ev session
              (str "__import__('vis_session_source').check(globals(), "
                   (json/write-str source :escape-slash false)
                   ")")))

(harness/defbuilt-test
  checks-without-running-source
  (let [session (harness/block-session)]
    (is (= {"problems" []} (check session "counter = 1")))
    (is (false? (harness/ev session "'counter' in globals()")))
    (is (= "syntax_error" (get-in (check session "break") ["problems" 0 "code"])))
    (is (= "empty_source" (get-in (check session "# Only a comment") ["problems" 0 "code"])))
    (is (= "string_source" (get-in (check session "'Only text'") ["problems" 0 "code"])))
    (is (= {"problems" [] "source" "print([1, 2 # End\n])"} (check session "print([1, 2 # End")))
    (is (= "syntax_error" (get-in (check session "print([1, 2)") ["problems" 0 "code"])))))

(harness/defbuilt-test
  syntax-problems-show-the-line
  ;; The model reads only the message, so a refused block names its line.
  (let [session (harness/block-session)
        message #(get-in (check session %) ["problems" 0 "message"])]
    (is (= "'[' was never closed\n\n1: x = [1, 2\n       ^" (message "x = [1, 2\ny = 3")))
    (is (= "closing parenthesis ')' does not match opening parenthesis '['\n\n2: print([1, 2)\n              ^"
           (message "x = 1\nprint([1, 2)")))
    (is (= "unexpected indent\n\n2:     y = 2\n       ^" (message "x = 1\n    y = 2")))
    (is (= "invalid character '—' (U+2014)\n\n1: x = 1 — 2\n         ^" (message "x = 1 — 2")))
    (is (= "'break' outside loop\n\n1: break\n   ^" (message "break")))))

(harness/defbuilt-test
  protects-bound-session-data
  (let [session (harness/block-session)]
    (runtime/exec! session "__import__('vis_session').bind_data(globals(), '{\"payload\": 7}')")
    (is (= "protected_name" (get-in (check session "payload = 1") ["problems" 0 "code"])))
    (is (= "protected_name"
           (get-in (check session "def write():\n global payload\n payload = 2")
                   ["problems" 0 "code"])))
    (is (= {"problems" []} (check session "def other():\n payload = 3")))
    (is (= 7 (harness/ev session "payload")))))
