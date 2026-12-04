(ns com.blockether.vis-python-runtime.session-council-test
  (:require [clojure.test :refer [is use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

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
