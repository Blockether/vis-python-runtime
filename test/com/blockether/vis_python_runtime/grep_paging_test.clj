(ns com.blockether.vis-python-runtime.grep-paging-test
  (:require [clojure.string :as str]
            [clojure.test :refer [is use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness :refer [block]]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

(defn- page
  [label offset token]
  {"__vis_page__" {"text" label
                   "next_offset" offset
                   "next" (when token {"door" "page_next" "token" token})
                   "all" {"door" "page_all" "token" "window"}
                   "data" {}}})

(defn- paging-session
  []
  (let [calls
        (atom [])

        handler
        (fn [[request]]
          (swap! calls conj request)
          (case (get request "token")
            "second"
            (page "second" 100 "last")

            "last"
            (page "last" nil nil)

            "window"
            (cond
              (= "page_pages" (get request "door"))
              [(page "second" 100 "last") (page "last" nil nil)]

              (string? (get request "max_pages"))
              {"__vis_file_error__" {"kind" "ValueError" "message" "Use a positive count."}}

              :else "host-rendered window")))]

    [(let [session (harness/tool-session {"grep" (fn [[spec]]
                                                     (if (= "plain" (get spec "query"))
                                                       "uncorrelated text says \"offset\": 7"
                                                       (page "first" 50 "second")))
                                            "__vis_page_call__" handler})]
       (runtime/install-sync-tool! session "__vis_page_call__")
       session)
     calls]))

(defn- ran
  [session code]
  (let [answer (block session code)]
    (is (nil? (:error answer)) (pr-str answer))
    (str/trim (str (:stdout answer)))))

(harness/defbuilt-test grep-page-continues-itself-test
                       (let [[session calls] (paging-session)]
                         (is (= "True True True 50 True"
                                (ran session
                                     (str "g = grep({'query': 'q'})\n"
                                          "print(isinstance(g, str), g.get('op') is None, "
                                          "''.join(g) == 'first', g.next_offset, g.is_capped)"))))
                         (is (empty? @calls))))

(harness/defbuilt-test
  grep-next-forwards-only-the-host-token-test
  (let [[session calls] (paging-session)]
    (is (= "second 100 last None None"
           (ran session
                (str
                  "g = grep({'query': 'q'})\n" "g.next_offset = 100000\n"
                  "second = next(g)\nlast = next(second)\n"
                  "print(second, second.next_offset, last, last.next_offset, next(last, None))"))))
    (is (= [{"door" "page_next" "token" "second"} {"door" "page_next" "token" "last"}] @calls))))

(harness/defbuilt-test grep-pages-and-all-test
                       (let [[session calls] (paging-session)]
                         (is (= "first second last\nhost-rendered window"
                                (ran session
                                     (str "g = grep({'query': 'q'})\n"
                                          "print(*g.pages())\n"
                                          "print(g.all(max_pages=2))"))))
                         (is (= [{"door" "page_pages" "token" "window" "max_pages" nil}
                                 {"door" "page_all" "token" "window" "max_pages" 2}] @calls))))

(harness/defbuilt-test grep-window-forwards-the-raw-count-test
                       (let [[session calls] (paging-session)]
                         (is (= "Use a positive count."
                                (ran session
                                     (str "g = grep({'query': 'q'})\n"
                                          "try:\n    g.all('2')\n"
                                          "except ValueError as exc:\n    print(exc)"))))
                         (is (= [{"door" "page_all" "token" "window" "max_pages" "2"}] @calls))))

(harness/defbuilt-test grep-text-does-not-infer-a-continuation-test
                       (let [[session calls] (paging-session)]
                         (is (= "True False"
                                (ran session
                                     (str "g = grep({'query': 'plain'})\n"
                                          "print(isinstance(g, str), hasattr(g, 'next_offset'))"))))
                         (is (empty? @calls))))

(harness/defbuilt-test
  real-task-arguments-use-the-generic-wire-reference-test
  (let [calls
        (atom [])

        session
        (harness/tool-session {"start" (constantly {"__vis_host_task__" {"id" "task-1"
                                                                         "kind" "subagent"
                                                                         "name" "Child"
                                                                         "child_id" "a1"
                                                                         "child_session_id"
                                                                         "session-1"}})
                               "use" (fn [args]
                                       (swap! calls conj args)
                                       "ok")})]

    (is (= "ok\nok"
           (ran session
                (str "handle = start()\n" "print(use({'children': [handle]}))\n"
                     "__vis_typed_handles__ = True\n" "print(use({'children': [handle]}))"))))
    (is (= [[{"children" ["session-1"]}]
            [{"children" [{"__vis_handle__" {"kind" "task" "id" "task-1"}}]}]]
           @calls))))

(harness/defbuilt-test
  shell-snapshot-keeps-host-display-separate-from-fields-test
  (let [snapshot
        {"id" "process-1" "status" "running" "out" "actual output"}

        display
        {"__vis_display__" "formatted output" "value" snapshot}

        session
        (harness/tool-session {"start" (constantly {"__vis_shell_task__" {"id" "task-1"
                                                                          "kind" "shell"
                                                                          "name" "Shell"
                                                                          "token" "initial"
                                                                          "snapshot" display}})
                               "__vis_shell_snapshot__" (constantly display)})]

    (is (= "actual output formatted output running"
           (ran session
                (str "def __vis_with_display__(result, text):\n" "    result._vis_display = text\n"
                     "handle = start()\nsnapshot = handle.snapshot()\n"
                     "print(handle.out, snapshot._vis_display, snapshot['status'])"))))))
