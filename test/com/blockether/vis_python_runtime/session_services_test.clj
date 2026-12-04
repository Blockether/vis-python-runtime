(ns com.blockether.vis-python-runtime.session-services-test
  (:require [clojure.string :as str]
            [clojure.test :refer [is use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness]))

(use-fixtures :each (fn [run] (try (run) (finally (harness/close-sessions!)))))

(harness/defbuilt-test
  a-file-shim-keeps-its-admission
  (let [session (harness/block-session)]
    (runtime/exec! session
      (str "import vis_session as _bindings\n"
           "_row = {'tool': 'session.show', 'summary': 'Read a page.', 'contract': {'parameters': []}}\n"
           "_bindings.bind_tools(globals(), json.dumps([[_row], []]))\n"
           "_saved_show = show\n"
           "_bindings.bind_tools(globals(), json.dumps([[], ['session.show']]))\n"))
    (is (false? (harness/ev session "'show' in globals()")))
    (runtime/exec! session "_bindings.bind_tools(globals(), json.dumps([[_row], []]))")
    (is (harness/truthy session "show is not _saved_show"))
    (is (str/includes? (:error (harness/block session "_saved_show('fixture.txt')"))
                       "tool_not_bound"))
    (runtime/exec! session
      "_bindings.bind_tools(globals(), json.dumps([[], ['session.show']]))")))
