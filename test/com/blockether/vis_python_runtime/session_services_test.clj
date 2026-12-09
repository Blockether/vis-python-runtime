(ns com.blockether.vis-python-runtime.session-services-test
  (:require [clojure.string :as str]
            [clojure.test :refer [is testing use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

(harness/defbuilt-test
  discovery-reads-new-shims-without-a-name-list
  (let
    [session
     (harness/block-session)

     result
     (harness/block
       session
       (str
         "from unittest.mock import patch\n" "import vis_session as bindings\n"
         "import vis_session_services as services\n" "from vis_session_discovery import _facts\n"
         "def echo(value, *, repeat=1):\n" "    'Repeat a value.'\n"
         "    return [value] * repeat\n"
         "row = dict(tool='session.new_shim', summary='Repeat a value.', contract=dict(parameters=[]))\n"
         "with patch.object(services, 'wrap', lambda *args: echo):\n"
         "    bindings.bind_tools(globals(), json.dumps([[row], []]))\n"
         "for full in (False, True):\n" "    facts = _facts(globals(), full_page=full)\n"
         "    assert facts['sigs'].get('echo') == '(value, *, repeat=1)', facts['sigs']\n"
         "    assert facts['kinds']['echo'] == 'tool'\n"
         "    assert facts['docs']['echo'] == 'Repeat a value.'\n"
         "bindings.bind_tools(globals(), json.dumps([[], ['session.new_shim']]))\n"
         "facts = _facts(globals(), full_page=True)\n"
         "assert 'echo' not in facts['sigs'] and 'echo' not in facts['names']\n"))]

    (is (nil? (:error result)) (pr-str result))))

(harness/defbuilt-test
  a-file-shim-keeps-its-admission
  (let [session (harness/block-session)]
    (runtime/exec!
      session
      (str
        "import vis_session as _bindings\n"
        "_row = {'tool': 'session.show', 'summary': 'Read a page.', 'contract': {'parameters': []}}\n"
        "_bindings.bind_tools(globals(), json.dumps([[_row], []]))\n"
        "_saved_show = show\n"
        "_bindings.bind_tools(globals(), json.dumps([[], ['session.show']]))\n"))
    (is (false? (harness/ev session "'show' in globals()")))
    (runtime/exec! session "_bindings.bind_tools(globals(), json.dumps([[_row], []]))")
    (is (harness/truthy session "show is not _saved_show"))
    (is (str/includes? (:error (harness/block session "_saved_show('fixture.txt')"))
                       "tool_not_bound"))
    (runtime/exec! session "_bindings.bind_tools(globals(), json.dumps([[], ['session.show']]))")))

(harness/defbuilt-test
  read-session-is-discoverable-and-uses-the-admitted-history-callback
  (let [session
        (harness/block-session)

        result
        (harness/block
          session
          (str
            "from unittest.mock import patch\n"
            "import vis_session as bindings\n" "from vis_session_discovery import _facts\n"
            "row = dict(tool='session.read_session', summary='Inspect a saved session.',"
            " contract=dict(parameters=[dict(name=k) for k in ('session_id','view','turn')]))\n"
            "bindings.bind_tools(globals(), json.dumps([[row], []]))\n"
            "facts = _facts(globals(), full_page=True)\n"
            "assert 'read_session' in facts['names']\n"
            "assert facts['sigs']['read_session'] == '(session_id=None, **options)'\n"
            "sent = []\n" "def invoke(target, payload):\n"
            "    assert target == 'session.read_session'\n" "    sent.append(json.loads(payload))\n"
            "    return json.dumps({'value': {'op': 'read_session', 'turn': {'position': 1}}})\n"
            "with patch.object(bindings, 'host_call', invoke):\n"
            "    assert read_session().turn.position == 1\n" "    read_session('child', turn=1)\n"
            "    read_session({'session_id': 'parent'}, view='logs')\n"
            "    read_session(session_id='sibling')\n"
            "assert sent == [{}, {'session_id':'child','turn':1},"
            " {'session_id':'parent','view':'logs'}, {'session_id':'sibling'}]\n"
            "cached = read_session\n"
            "bindings.bind_tools(globals(), json.dumps([[], ['session.read_session']]))\n"
            "assert 'read_session' not in globals()\n" "try: cached()\n"
            "except RuntimeError as err: assert err.vis_data['code'] == 'tool_not_bound'\n"
            "else: raise AssertionError('The removed history callback was still reachable.')\n"))]

    (is (nil? (:error result)) (pr-str result))))

(harness/defbuilt-test
  a-declared-group-uses-its-signature-and-records
  (let
    [session
     (harness/block-session)

     result
     (harness/block
       session
       (str
         "import inspect\nfrom unittest.mock import patch\nimport vis_session as _bindings\n"
         "parameters = [dict(name='base', kind='positional_only'),\n"
         "              dict(name='size', kind='positional_or_keyword', has_default=True),\n"
         "              dict(name='rows', kind='var_positional'),\n"
         "              dict(name='label', kind='keyword_only'),\n"
         "              dict(name='options', kind='var_keyword')]\n"
         "public = dict(parameters=parameters, returns={'sequence_field':'results'})\n"
         "row = dict(tool='sample/answer', summary='Find an answer.', public_contract=public,\n"
         "           contract=dict(declared_signature=True, parameters=parameters))\n"
         "_bindings.bind_tools(globals(), json.dumps([[row], []]))\n"
         "assert str(inspect.signature(sample.answer)) == '(base, /, size=Ellipsis, *rows, label, **options)'\n"
         "assert sample.answer.contract['name'] == 'sample.answer'\n"
         "assert 'Sequence over results' in sample.answer.__doc__\n"
         "assert 'sample' in _bindings.binding_names()\n"
         "from vis_session_discovery import _facts\n"
         "facts = _facts(globals(), full_page=True)\n"
         "assert facts['kinds']['sample.answer'] == 'tool'\n"
         "assert 'Sequence over results' in facts['docs']['sample.answer']\n"
         "def invoke(target, payload):\n"
         "    assert target == 'sample/answer'\n"
         "    assert json.loads(payload) == dict(base=1,size=2,rows=[3],label='x',options={'n':4})\n"
         "    return json.dumps({'value': {'__vis_object__': 'Hits', '__vis_attrs__': {'results': [42]},\n"
         "                                 '__vis_sequence_field__': 'results'}})\n"
         "with patch.object(_bindings, 'host_call', invoke):\n"
         "    hits = sample.answer(1, 2, 3, label='x', n=4)\n"
         "    assert len(hits) == 1 and hits[0] == 42 and hits.results == [42]\n"
         "    try: sample.answer(1)\n"
         "    except TypeError: pass\n"
         "    else: raise AssertionError('The keyword-only argument was required.')\n"
         "old = sample.answer\n"
         "_bindings.bind_tools(globals(), json.dumps([[], ['sample/answer']]))\n"
         "assert 'sample' not in globals()\n" "try: old(1, label='x')\n"
         "except RuntimeError as err: assert err.vis_data['code'] == 'tool_not_bound'\n"
         "else: raise AssertionError('The stale member could still run.')\n"))]

    (is (nil? (:error result)) (pr-str result))))

(harness/defbuilt-test
  a-namespaced-tool-binds-at-its-path-with-its-doc
  (let [session
        (harness/block-session)

        result
        (harness/block
          session
          (str "import inspect\nfrom unittest.mock import patch\nimport vis_session as _bindings\n"
               "parameters = [dict(name='text', required=True, type='string'),\n"
               "              dict(name='mark', required=False, default='!', aliases=['suffix'])]\n"
               "row = dict(tool='py.shout_text', summary='Shout the text.\\nMore prose.',\n"
               "           contract=dict(parameters=parameters, path=['py', 'shout_text']))\n"
               "_bindings.bind_tools(globals(), json.dumps([[row], []]))\n"
               "assert 'py_shout_text' not in globals()\n"
               "assert str(inspect.signature(py.shout_text)) == \"(text, mark='!')\"\n"
               "assert 'py' in _bindings.binding_names()\n"
               "from vis_session_discovery import _facts\n"
               "facts = _facts(globals(), full_page=False)\n"
               "assert 'py.shout_text' in facts['names'], facts['names']\n"
               "assert facts['docs']['py.shout_text'].startswith('Shout the text.')\n"
               "assert facts['kinds']['py.shout_text'] == 'tool'\n" "sent = []\n"
               "def invoke(target, payload):\n" "    sent.append((target, json.loads(payload)))\n"
               "    return json.dumps({'value': {'__vis_object__': 'Message', '__vis_attrs__': {'text': 'HI?'}}})\n"
               "with patch.object(_bindings, 'host_call', invoke):\n"
               "    result = py.shout_text('hi', '?')\n"
               "    assert type(result).__name__ == 'Message' and result.text == 'HI?'\n"
               "    py.shout_text([result])\n"
               "    py.shout_text(text='hi', suffix='?')\n"
               "    try: py.shout_text('a', 'b', 'c')\n" "    except TypeError: pass\n"
               "    else: raise AssertionError('Too many positional arguments passed.')\n"
               "    try: py.shout_text('a', text='b')\n"
               "    except TypeError: pass\n"
               "    else: raise AssertionError('A value named twice passed.')\n"
               "assert sent == [('py.shout_text', dict(text='hi', mark='?')),\n"
               "                ('py.shout_text', dict(text=[{'__vis_object__': 'Message', '__vis_attrs__': {'text': 'HI?'}}])),\n"
               "                ('py.shout_text', dict(text='hi', suffix='?'))], sent\n"
               "flat = dict(tool='py.plain', summary='', contract=dict(parameters=[]))\n"
               "_bindings.bind_tools(globals(), json.dumps([[flat], ['py.shout_text']]))\n"
               "assert 'py' not in globals() and 'py_plain' in globals()\n"
               "_bindings.bind_tools(globals(), json.dumps([[], ['py.plain']]))\n"))]

    (is (nil? (:error result)) (pr-str result))))

(harness/defbuilt-test
  the-shell-verb-is-powershell-on-windows
  (let [session (harness/block-session)]
    (runtime/exec! session
                   (str "import vis_session as _bindings, vis_session_shell as _shell\n"
                        "_row = {'tool': 'session.shell', 'summary': 'Start a shell.',"
                        " 'contract': {'parameters': [{'name': 'options', 'required': True}]}}\n"
                        "_shell.os_name = 'nt'\n"
                        "try:\n" "    _bindings.bind_tools(globals(), json.dumps([[_row], []]))\n"
                        "finally:\n" "    _shell.os_name = 'posix'\n"))
    (is (harness/truthy session "'powershell' in globals() and 'bash' not in globals()"))
    (runtime/exec! session "_bindings.bind_tools(globals(), json.dumps([[], ['session.shell']]))")
    (is (false? (harness/ev session "'powershell' in globals()")))))

(def ^:private fake-shell
  "Package shell services over a fake host: each command exits at the first wait."
  (str "import vis_session_shell as _shell\n" "_calls = []\n"
       "def _snap(status, out):\n" "    return {'display': 'shell run-1: ' + status,\n"
       "            'snapshot': {'id': 'run-1', 'status': status, 'out': out,\n"
       "                         'shell': 'bash', 'log_path': '/logs/run-1.log', 'next_offset': len(out),\n"
       "                         'exit': None if status == 'running' else 0}}\n"
       "def _start(options):\n" "    _calls.append('start')\n"
       "    return {'id': 'run-1', 'name': 'bash', 'token': len(_calls), **_snap('running', '')}\n"
       "def _wait(refs, timeout):\n"
       "    _calls.append('wait')\n"
       "    return {'done': [0], 'pending': [], 'finished': [_snap('exited', 'hi\\n')]}\n"
       "_session_shell_wait = _wait\n"
       "_session_shell_operation = lambda ref, operation, options: _snap('running', '')\n"
       "_bind, wait = _shell._bindings(globals())\n" "bash = _bind(_start)\n"))

(harness/defbuilt-test
  bash-gives-the-result-at-the-top-level
  (let [session (harness/block-session)]
    (runtime/exec! session fake-shell)
    (is (= {"out" "hi\n" "shell" "bash" "task" false "calls" ["start" "wait"]}
           (harness/printed
             (harness/block session
                            (str "r = bash('echo hi')\n"
                                 "print(json.dumps({'out': r.out, 'shell': r.shell, 'task': isinstance(r, HostTask),"
                                 " 'calls': _calls}))")))))
    (testing "old prompts still call the handle methods on the result"
      (is (= {"out" "hi\n" "done" true "waited" [1 0] "calls" ["start" "wait"]}
             (harness/printed
               (harness/block session
                              (str "_calls.clear()\n"
                                   "r = bash('echo hi')\n" "done, pending = wait(r, timeout=3)\n"
                                   "print(json.dumps({'out': r.result().out, 'done': r.done(),"
                                   " 'waited': [len(done), len(pending)], 'calls': _calls}))"))))))
    (is (= "hi\n"
           (harness/printed (harness/block session
                                           (str "r = await bash('echo hi')\n"
                                                "print(json.dumps(r.out))")))))
    (is (= "hi\n"
           (harness/printed (harness/block session
                                           (str "def run():\n" "    r = bash('echo hi')\n"
                                                "    return r.out\n" "print(json.dumps(run()))")))))
    (is (= {"task" true "calls" ["start"]}
           (harness/printed (harness/block session
                                           (str "_calls.clear()\n"
                                                "h = bash('sleep 9', background=True)\n"
                                                "print(json.dumps({'task': isinstance(h, HostTask),"
                                                " 'calls': _calls}))")))))))

(harness/defbuilt-test
  foreground-shell-yields-and-keeps-its-handle
  (let [session (harness/block-session)]
    (runtime/exec! session fake-shell)
    (is (= {"task" true "status" "running" "id" "run-1" "log_path" "/logs/run-1.log"
            "next_offset" 0 "moved" true "bounded" true "waits" [0.01 0.01 2] "done" true "out" "hi\n"}
           (harness/printed
             (harness/block session
                            (str "import time as _time\n"
                                 "def _pending(refs, timeout):\n"
                                 "    _calls.append(timeout)\n"
                                 "    if timeout <= 0.01:\n"
                                 "        _time.sleep(timeout)\n"
                                 "        return {'done': [], 'pending': [0], 'finished': []}\n"
                                 "    return _wait(refs, timeout)\n"
                                 "_session_shell_wait = _pending\n"
                                 "_old_budget = _shell._FOREGROUND_WAIT\n"
                                 "_now = _time.monotonic()\n"
                                 "try:\n"
                                 "    _shell._FOREGROUND_WAIT = 0.01\n"
                                 "    h = bash('sleep 9')\n"
                                 "    h2 = bash('sleep 9', wait=60)\n"
                                 "finally:\n"
                                 "    _shell._FOREGROUND_WAIT = _old_budget\n"
                                 "row = {'task': isinstance(h, ShellTask) and isinstance(h2, ShellTask), 'status': h.status,\n"
                                 "       'id': h.id, 'log_path': h.log_path, 'next_offset': h.next_offset,\n"
                                 "       'moved': 'session[\"shells\"]' in h.note, 'bounded': _time.monotonic() - _now < 1}\n"
                                 "done, pending = wait(h, timeout=2)\n"
                                 "row.update(waits=[x for x in _calls if isinstance(x, (int, float))],\n"
                                 "           done=h in done and not pending, out=h.out)\n"
                                 "print(json.dumps(row))")))))))
