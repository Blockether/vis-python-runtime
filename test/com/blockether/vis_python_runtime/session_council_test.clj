(ns com.blockether.vis-python-runtime.session-council-test
  (:require [clojure.test :refer [is use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

(harness/defbuilt-test
  council-methods-are-discoverable-until-removed
  (let
    [session
     (harness/block-session)

     result
     (harness/block
       session
       (str
         "import vis_session as bindings\n"
         "from vis_session_discovery import _facts, _live_facts\n"
         "from vis_session_discovery import bindings as discovery_bindings\n"
         "def row(tool, required, optional=()):\n"
         "    return dict(tool=tool, summary='Council session service.', contract=dict(\n"
         "        parameters=[dict(name=n, required=True) for n in required] +\n"
         "                   [dict(name=n, required=False) for n in optional]))\n"
         "rows = [row('council.publish', ['content'], ['reply_to', 'ping']),\n"
         "        row('council.read', [], ['thread_id', 'after', 'limit']),\n"
         "        row('council.run', ['tasks']), row('council.changed', [], ['after'])]\n"
         "bindings.bind_tools(globals(), json.dumps([rows, []]))\n"
         "expected = {'council.publish': '(content, *, reply_to=None, ping=None)',\n"
         "            'council.read': '(*, thread_id=None, after=None, limit=None)',\n"
         "            'council.run': '(tasks)', 'council.changed': '(*, after=None)'}\n"
         "for full in (False, True):\n"
         "    facts = _facts(globals(), full_page=full)\n"
         "    assert set(expected) <= set(facts['names']), facts['names']\n"
         "    for name, signature in expected.items():\n"
         "        assert facts['kinds'][name] == 'tool'\n"
         "        assert facts['sigs'][name] == signature, facts['sigs'][name]\n"
         "        assert facts['docs'][name] == 'Council session service.'\n"
         "        assert _live_facts(globals(), name)['signature'] == signature\n"
         "help_page = discovery_bindings(globals(), lambda facts, name, live: name, None)['doc']\n"
         "assert help_page(council.publish) == 'council.publish'\n"
         "assert help_page('council.publish') == 'council.publish'\n"
         "saved = council.publish\n"
         "bindings.bind_tools(globals(), json.dumps([[], ['council.publish']]))\n"
         "assert 'council.publish' not in _facts(globals(), full_page=False)['names']\n"
         "assert not hasattr(council, 'publish')\n"
         "try: await saved('An old handle must not publish.')\n"
         "except RuntimeError as err: assert err.vis_data['code'] == 'tool_not_bound'\n"
         "else: raise AssertionError('The removed Council callback was still reachable.')\n"
         "bindings.bind_tools(globals(), json.dumps([rows[:1], []]))\n"
         "assert 'council.publish' in _facts(globals(), full_page=True)['names']\n"
         "bindings.bind_tools(globals(), json.dumps([[], list(expected)]))\n"
         "assert not set(expected).intersection(_facts(globals(), full_page=False)['names'])\n"
         "assert 'council' not in globals()\n"))]

    (is (nil? (:error result)) (pr-str result))))

(harness/defbuilt-test
  owned-task-bindings
  (let [session (harness/block-session)]
    (runtime/exec!
      session
      (str
        "import vis_session as _bindings\n"
        "from unittest.mock import patch\n" "def contract(tool, *names):\n"
        "    return {'tool': tool, 'summary': tool, 'contract': {'parameters': [\n"
        "        {'name': name, 'required': name != 'after'} for name in names]}}\n"
        "bindings = [contract('council.run', 'tasks'), contract('council.changed', 'after'),\n"
        "            contract('session.council_task_operation', 'operation', 'requests')]\n"
        "_bindings.bind_tools(globals(), json.dumps([bindings, []]))\n"
        "descriptor = dict(id='attempt-1', kind='subagent', name='council a1', child_id='a1',\n"
        "                  child_session_id='child-1', restore_key='ticket-1')\n"
        "def fake_call(tool, payload):\n"
        "    arguments = json.loads(payload)\n" "    if tool == 'council.run':\n"
        "        return json.dumps({'value': {'__vis_subagent_tasks__': [descriptor]}})\n"
        "    if tool == 'council.changed':\n"
        "        assert arguments == {'after': None}\n"
        "        return json.dumps({'value': {'__vis_host_task__': dict(\n"
        "            id='watch-1', name='council.changed()', restore_key='ticket-2')}})\n"
        "    operation, requests = arguments['operation'], arguments['requests']\n"
        "    assert tool == 'session.council_task_operation'\n" "    if operation == 'list':\n"
        "        return json.dumps({'value': [descriptor]})\n"
        "    assert all(r['handle']['token'] == ('ticket-1' if r['handle']['id'] == 'attempt-1'\n"
        "                                        else 'ticket-2') for r in requests)\n"
        "    return json.dumps({'value': [True] * len(requests)})\n"
        "def install_fake():\n" "    return patch.object(_bindings, 'host_call', fake_call)\n"))
    (let
      [result
       (harness/block
         session
         (str
           "import asyncio\n" "with install_fake():\n"
           "    child, = await council.run(['Check a fixture.'])\n"
           "    assert (child.id, child.session_id, child.task_id) == ('a1', 'child-1', 'attempt-1'), 'ids'\n"
           "    assert child in asyncio.all_tasks(), 'all_tasks'\n"
           "    watch = council.changed()\n"
           "    assert watch is not child and watch.cancel() and child.cancel(), 'cancel'\n"
           "    print('Task handles work.')"))]
      (is (nil? (:error result)) (pr-str result))
      (is (= "Task handles work.\n" (:stdout result))))))
