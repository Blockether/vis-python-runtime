(ns com.blockether.vis-python-runtime.session-services-test
  (:require [clojure.string :as str]
            [clojure.test :refer [is use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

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
  the-shell-verb-is-powershell-on-windows
  (let [session (harness/block-session)]
    (runtime/exec! session
                   (str "import vis_session as _bindings, vis_session_shell as _shell\n"
                        "_row = {'tool': 'session.bash', 'summary': 'Start a shell.',"
                        " 'contract': {'parameters': [{'name': 'options', 'required': True}]}}\n"
                        "_shell.os_name = 'nt'\n"
                        "try:\n" "    _bindings.bind_tools(globals(), json.dumps([[_row], []]))\n"
                        "finally:\n" "    _shell.os_name = 'posix'\n"))
    (is (harness/truthy session "'powershell' in globals() and 'bash' not in globals()"))
    (runtime/exec! session "_bindings.bind_tools(globals(), json.dumps([[], ['session.bash']]))")
    (is (false? (harness/ev session "'powershell' in globals()")))))
