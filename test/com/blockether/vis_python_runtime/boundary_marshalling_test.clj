(ns com.blockether.vis-python-runtime.boundary-marshalling-test
  "How a value crosses the host/guest boundary in either direction
   (`resources/vis-python/async_runtime.py`'s `__vis_pyify__`, and
   `resources/vis-python/vis_runtime.py`'s `_tool_arg`).

   Inbound, `__vis_pyify__` runs over the value of EVERY top-level statement, so
   it is the one function that can quietly change a value the model just built.
   Its rule is narrow on purpose: rebuild ONLY a foreign host proxy into a real
   dict/list, and leave everything native alone. The rule it replaced —
   rebuilding by an allowlist of shapes — silently downgraded set/tuple/frozenset
   to list and a dict subclass to dict, so a plain `s = set(); s.add(1)` came back
   as `'list' object has no attribute 'add'`. These cases pin that a container the
   model built keeps its type, its methods, and its IDENTITY across the settle.

   Outbound, an argument JSON cannot carry reaches the host as data or text. A
   record — a dataclass instance a tool answered or the model built — crosses as
   its public fields, so one tool's result can be handed to the next. A path the
   model spelled as an OBJECT is still a path: every `os.PathLike` crosses as
   its FILESYSTEM string, at any depth of the arguments, `pathlib` or duck-typed
   alike. A path-like whose `__fspath__` REFUSES is not a path — it crosses as
   its `str`, and the call it appears in still completes.

   Ported from Vis' `env_python_test`. What stayed there is the HOST's half: vis
   binds its own tools, so the tool here is a stub bound through the runtime's
   own host mechanism."
  (:require [clojure.string :as str]
            [clojure.test :refer [is testing use-fixtures]]
            [com.blockether.vis-python-runtime.harness :as harness :refer [block]]))

(use-fixtures :each
              (fn [run]
                (try (run) (finally (harness/close-sessions!)))))

(defn- ran
  "Run `code` as a block, expecting it not to raise, and answer what it PRINTED,
   trimmed — a block's one success channel."
  [session code]
  (let [answer (block session code)]
    (is (nil? (:error answer)) code)
    (str/trim (str (:stdout answer)))))

;; Regression Blockether/vis#240: generated records share attribute and field-name access.
(harness/defbuilt-test
  generated-record-subscription-test
  (let [session (harness/tool-session
                  {"ledger.status" (fn [[state]]
                                     {"__vis_object__" "BuildStatus"
                                      "__vis_attrs__" {"state" state
                                                       "items" [{"__vis_object__" "Job"
                                                                 "__vis_attrs__" {"number" 42}}]
                                                       "keys" "keys field"
                                                       "values" "values field"
                                                       "get" nil}})
                   "ledger.empty" (fn [_]
                                    {"__vis_object__" "Empty" "__vis_attrs__" {}})})]
    (testing "top-level and nested records keep field values and mapping-name collisions"
      (is (= "records readable"
             (ran session
                  (str "import collections.abc\n" "item = await ledger.status('ready')\n"
                       "assert item['state'] == item.state == 'ready'\n"
                       "assert item['items'][0]['number'] == item['items'][0].number == 42\n"
                       "assert item['keys'] == 'keys field' and item['values'] == 'values field'\n"
                       "assert list(item.keys()) == ['state', 'items', 'keys', 'values', 'get']\n"
                       "assert item['get'] is None and item.get('state') == 'ready'\n"
                       "again = await ledger.status('again')\n"
                       "assert again['state'] == 'again' and item['state'] == 'ready'\n"
                       "assert isinstance(item, collections.abc.Mapping)\n"
                       "assert not hasattr(item, '__dict__')\n" "print('records readable')")))))
    ;; dict() and ** read the fields; a field named keys is read by key.
    (testing "dict and ** unpacking read the record fields"
      (is (= "records unpack"
             (ran session
                  (str "import pickle\n"
                       "job = item['items'][0]\n" "assert list(job.keys()) == ['number']\n"
                       "assert dict(job) == {'number': 42} and {**job} == {'number': 42}\n"
                       "assert dict(await ledger.empty()) == {}\n"
                       "assert item['keys'] == 'keys field'\n"
                       "again = pickle.loads(pickle.dumps(job))\n"
                       "assert again == job and type(again).__name__ == 'Job'\n"
                       "print('records unpack')")))))
    ;; Regression Blockether/vis#462: a record answers the mapping methods and JSON.
    (testing "mapping methods and json.dumps read the record fields"
      (is
        (= "records serialize"
           (ran session
                (str "import json\n"
                     "assert job.get('number') == 42 and job.get('missing') is None\n"
                     "assert job.get('missing', 7) == 7\n"
                     "assert list(job.items()) == [('number', 42)] and list(job.values()) == [42]\n"
                     "assert json.loads(json.dumps(job)) == {'number': 42}\n"
                     "rows = json.dumps({'rows': [job]}, indent=1)\n"
                     "assert json.loads(rows) == {'rows': [{'number': 42}]}\n"
                     "assert json.loads(json.dumps(item))['items'] == [{'number': 42}]\n"
                     "assert json.loads(json.dumps(await ledger.empty())) == {}\n"
                     "assert json.loads(json.dumps(job, default=str)) == {'number': 42}\n"
                     "assert json.JSONEncoder.default.__module__ == 'json.encoder'\n"
                     "assert item['items'] == [job] and list(item) == list(item.keys())\n"
                     "try:\n    json.dumps(object())\n" "except TypeError:\n    pass\n"
                     "else:\n    raise AssertionError('an unknown object serialized')\n"
                     "print('records serialize')")))))
    (testing "unknown names show the shape of the record, never expose class attributes"
      (is
        (=
          "missing fields explained"
          (ran
            session
            (str
              "for key in ('missing', '__class__', '__getitem__'):\n"
              "    try:\n        item[key]\n" "    except KeyError as exc:\n"
              "        assert key in str(exc) and 'BuildStatus' in str(exc)\n"
              "        assert all(name in str(exc) for name in ('state', 'items', 'keys', 'values', 'get'))\n"
              "    else:\n        raise AssertionError('unknown field accepted')\n"
              "empty = await ledger.empty()\n"
              "try:\n    empty['missing']\n"
              "except KeyError as exc:\n    assert 'Shape: {}' in str(exc)\n"
              "else:\n    raise AssertionError('empty record accepted a field')\n"
              "print('missing fields explained')")))))
    ;; Regression Blockether/vis#259: a guessed attribute is explained like a guessed key.
    (testing "unknown attributes show the shape of the record and keep getattr fallbacks"
      (is
        (=
          "missing attributes explained"
          (ran
            session
            (str
              "for name in ('methods', '__dict__'):\n"
              "    try:\n        getattr(item, name)\n" "    except AttributeError as exc:\n"
              "        assert name in str(exc) and 'BuildStatus' in str(exc)\n"
              "        assert all(field in str(exc) for field in ('state', 'items', 'keys', 'values', 'get'))\n"
              "    else:\n        raise AssertionError('unknown attribute accepted')\n"
              "assert not hasattr(item, 'methods')\n"
              "assert getattr(item, 'methods', 'fallback') == 'fallback'\n"
              "try:\n    item['items'][0].missing\n"
              "except AttributeError as exc:\n    assert 'Job has no field' in str(exc) and 'number' in str(exc)\n"
              "else:\n    raise AssertionError('nested record accepted an attribute')\n"
              "try:\n    empty.missing\n"
              "except AttributeError as exc:\n    assert 'Shape: {}' in str(exc)\n"
              "else:\n    raise AssertionError('empty record accepted an attribute')\n"
              "print('missing attributes explained')")))))
    (testing "non-string indices and both assignment forms remain unsupported"
      (is
        (= "records frozen"
           (ran session
                (str "for key in (0, -1, None, ['state'], slice(None)):\n"
                     "    try:\n        item[key]\n"
                     "    except TypeError as exc:\n        assert 'string' in str(exc)\n"
                     "    else:\n        raise AssertionError('non-string field accepted')\n"
                     "try:\n    item['state'] = 'changed'\n" "except TypeError:\n    pass\n"
                     "else:\n    raise AssertionError('mutable subscription')\n"
                     "try:\n    item['items'][0].number = 99\n"
                     "except AttributeError:\n    pass\n"
                     "else:\n    raise AssertionError('mutable nested record')\n"
                     "try:\n    del item.state\n" "except AttributeError:\n    pass\n"
                     "else:\n    raise AssertionError('field deleted')\n"
                     "for change in (lambda: item.update(state='x'), lambda: item.pop('state'),\n"
                     "               lambda: item.popitem(), lambda: item.clear(),\n"
                     "               lambda: item.setdefault('new', 1),\n"
                     "               lambda: item.__delitem__('state'),\n"
                     "               lambda: item.__ior__({'state': 'x'}),\n"
                     "               lambda: item.__init__({'state': 'x'})):\n"
                     "    try:\n        change()\n"
                     "    except TypeError as exc:\n        assert 'read-only' in str(exc)\n"
                     "    else:\n        raise AssertionError('record changed')\n"
                     "assert item['state'] == 'ready' and item['items'][0]['number'] == 42\n"
                     "print('records frozen')")))))
    (testing "a record lists its fields, copies by value and builds again from its class"
      (is (= "records copy"
             (ran session
                  (str "import copy\n"
                       "assert {'state', 'items', 'keys'} <= set(dir(item))\n"
                       "twin = copy.copy(item)\n"
                       "assert type(twin) is type(item) and twin == item and twin is not item\n"
                       "made = type(item)({'state': 'x'})\n"
                       "assert str(made) == \"{'state': 'x'}\" and made.state == 'x'\n"
                       "print('records copy')")))))
    (testing "a cyclic argument is refused by name, not by the recursion limit"
      (is (= "cycle refused"
             (ran session
                  (str "loop = [item]\nloop.append(loop)\n"
                       "try:\n    await ledger.status(loop)\n"
                       "except ValueError as exc:\n    assert 'Circular' in str(exc)\n"
                       "else:\n    raise AssertionError('cycle accepted')\n"
                       "print('cycle refused')")))))))

;; Regression Blockether/vis#256: only an explicit public list field grants sequence behavior.
(harness/defbuilt-test
  generated-record-sequence-test
  (let [page
        {"__vis_object__" "Page" "__vis_attrs__" {"title" "First"}}

        envelope
        {"__vis_object__" "PageList"
         "__vis_sequence_field__" "results"
         "__vis_attrs__" {"results" [page page] "total" 20}}

        session
        (harness/tool-session {"ledger.pages" (fn [[empty?]]
                                                (cond-> envelope
                                                  empty?
                                                  (assoc-in ["__vis_attrs__" "results"] [])))
                               "ledger.plain" (fn [_]
                                                (dissoc envelope "__vis_sequence_field__"))
                               "ledger.invalid" (fn [[field value]]
                                                  (-> envelope
                                                      (assoc "__vis_sequence_field__" field)
                                                      (assoc-in ["__vis_attrs__" "results"]
                                                                value)))})]

    (is
      (= "sequence behavior verified"
         (ran session
              (str "r = await ledger.pages(False)\n"
                   "assert [p.title for p in r] == ['First', 'First']\n"
                   "assert len(r) == 2 and r.total == 20 and bool(r)\n"
                   "assert r[0] is r.results[0] and r[-1] is r.results[-1]\n"
                   "assert r[:] == r.results and r[::-1] == r.results[::-1]\n"
                   "assert r['results'] is r.results and r['total'] == 20\n"
                   "assert next(iter(r))['title'] == 'First'\n"
                   "assert dict(r) == {'results': r.results, 'total': 20} == {**r}\n"
                   "assert [p.title for p in list(r)] == ['First', 'First']\n"
                   "assert list(r.keys()) == ['results', 'total'] and r[0] in r\n"
                   "assert not hasattr(r, '__dict__') and not hasattr(r, 'append')\n"
                   "for key in (2, -3):\n" "    try:\n        r[key]\n"
                   "    except IndexError:\n        pass\n"
                   "    else:\n        raise AssertionError('out of bounds accepted')\n"
                   "for key in (None, 1.5, [], {}):\n" "    try:\n        r[key]\n"
                   "    except TypeError:\n        pass\n"
                   "    else:\n        raise AssertionError('invalid index accepted')\n"
                   "try:\n    r['missing']\n"
                   "except KeyError as exc:\n    assert 'Shape: {results: list' in str(exc)\n"
                   "else:\n    raise AssertionError('unknown field accepted')\n"
                   "try:\n    r.results = []\n"
                   "except AttributeError:\n    pass\n"
                   "else:\n    raise AssertionError('field assignment accepted')\n"
                   "try:\n    r[0] = None\n" "except TypeError:\n    pass\n"
                   "else:\n    raise AssertionError('item assignment accepted')\n"
                   "empty = await ledger.pages(True)\n"
                   "assert not empty and len(empty) == 0 and list(empty) == []\n"
                   "print('sequence behavior verified')"))))
    ;; Regression Blockether/vis#462: a sequence record still reads and serializes by field.
    (is (= "sequence record serializes"
           (ran session
                (str "assert r.get('total') == 20 and list(r.values()) == [r.results, 20]\n"
                     "assert list(r.items()) == [('results', r.results), ('total', 20)]\n"
                     "pages = [{'title': 'First'}] * 2\n"
                     "assert json.loads(json.dumps(r)) == {'results': pages, 'total': 20}\n"
                     "print('sequence record serializes')"))))
    (is (= "plain record reads as a mapping"
           (ran session
                (str "plain = await ledger.plain()\n"
                     "assert plain['results'][0].title == 'First'\n"
                     "assert dict(plain) == {'results': plain.results, 'total': 20}\n"
                     "assert list(plain) == ['results', 'total'] and len(plain) == 2\n"
                     "try:\n    plain[0]\n"
                     "except TypeError as exc:\n    assert 'string' in str(exc)\n"
                     "else:\n    raise AssertionError('implicit sequence behavior')\n"
                     "print('plain record reads as a mapping')"))))
    (is (= "invalid declarations refused"
           (ran session
                (str
                  "for field, value in [(None, []), (0, []), ('missing', []), ('_private', []), "
                  "('results', None), ('results', {}), ('results', 'abc')]:\n"
                  "    try:\n        await ledger.invalid(field, value)\n"
                  "    except (TypeError, ValueError) as exc:\n"
                  "        assert 'sequence' in str(exc).lower()\n"
                  "    else:\n        raise AssertionError('invalid sequence metadata accepted')\n"
                  "print('invalid declarations refused')"))))))

;; Regression Blockether/vis#367: a model's own `str` text is the record's `str`;
;; its repr, fields and copies stay as before.
(harness/defbuilt-test
  generated-record-text-test
  (let [session (harness/tool-session
                  {"ledger.status" (fn [[text]]
                                     {"__vis_object__" "Status"
                                      "__vis_text__" text
                                      "__vis_attrs__" {"env" "DEV04"
                                                       "phase" {"__vis_object__" "Phase"
                                                                "__vis_attrs__" {"number" 2}}}})})]
    (is
      (=
        "record text verified"
        (ran
          session
          (str
            "import copy, pickle\n"
            "r = await ledger.status('STATUS: DEV04')\n"
            "assert str(r) == f'{r}' == 'STATUS: DEV04', str(r)\n"
            "assert repr(r) == \"{'env': 'DEV04', 'phase': {'number': 2}}\", repr(r)\n"
            "assert type(r).__name__ == 'Status' and type(r.phase).__name__ == 'Phase'\n"
            "assert str(r.phase) == repr(r.phase)\n"
            "assert list(r) == ['env', 'phase']\n"
            "assert str(copy.deepcopy(r)) == str(pickle.loads(pickle.dumps(r))) == 'STATUS: DEV04'\n"
            "for text in (None, 7):\n" "    plain = await ledger.status(text)\n"
            "    assert str(plain) == repr(plain), str(plain)\n"
            "print('record text verified')"))))))

;; Regression Blockether/vis#520: a printed record omits its empty fields, so a
;; subagent record does not show each absent key as None.
(harness/defbuilt-test
  record-repr-omits-empty-fields-test
  (let [session (harness/tool-session {"ledger.child" (fn [_]
                                                        {"__vis_object__" "SubagentRecord"
                                                         "__vis_attrs__" {"id" "a1"
                                                                          "status" "running"
                                                                          "answer" nil}})})]
    (is (= "empty fields omitted"
           (ran session
                (str "r = await ledger.child()\n"
                     "assert repr(r) == \"{'id': 'a1', 'status': 'running'}\", repr(r)\n"
                     "assert r['answer'] is None and r.answer is None\n"
                     "assert list(r) == ['id', 'status', 'answer']\n"
                     "print('empty fields omitted')"))))))

;; A record prints as the map it is, and `pprint` lays it out over lines like one,
;; so a reader sees that `r["key"]` works as well as `r.key`.
(harness/defbuilt-test
  record-prints-as-a-map-test
  (let [session (harness/tool-session {"ledger.roots" (fn [_]
                                                        {"__vis_object__" "View"
                                                         "__vis_attrs__" {"jailed" false
                                                                          "roots" [{"__vis_object__" "Root"
                                                                                    "__vis_attrs__" {"name" "a_path" "path" "/srv/one/two/three/four/five" "note" nil}}
                                                                                   {"__vis_object__" "Root"
                                                                                    "__vis_attrs__" {"name" "b_path" "path" "/srv/one/two/three/four/six" "note" nil}}]}})})]
    (is (= "records print as maps"
           (ran session
                (str "import pprint\n"
                     "r = await ledger.roots()\n"
                     "assert r['roots'][0]['name'] == r.roots[0].name == 'a_path'\n"
                     "text = pprint.pformat(r, width=60)\n"
                     "assert text.splitlines()[0] == \"{'jailed': False,\", text\n"
                     "assert \"'name': 'b_path'\" in text and 'Root(' not in text and 'note' not in text, text\n"
                     "assert len(text.splitlines()) > 3, text\n"
                     "print('records print as maps')"))))))

(harness/defbuilt-test
  pyify-container-preservation-test
  (let [session (harness/block-session)]
    (testing "a set/tuple/frozenset/defaultdict the block built keeps its native type"
      ;; `hasattr(s, 'add')` is the regression itself: the allowlist rebuild
      ;; handed back a list, and the next `s.add(...)` was an AttributeError.
      (is (= ["set=set add=True" "tuple=tuple" "frozenset=frozenset" "defaultdict=defaultdict"]
             (str/split-lines
               (ran session
                    (str "s = set()\n" "s.add(1); s.add(1); s.add(2)\n"
                         "t = (1, 2, 3)\n" "fs = frozenset([1, 1, 2])\n"
                         "from collections import defaultdict\n"
                         "dd = defaultdict(list); dd['x'].append(9)\n"
                         "print('set='+type(s).__name__, 'add='+str(hasattr(s,'add')))\n"
                         "print('tuple='+type(t).__name__)\n"
                         "print('frozenset='+type(fs).__name__)\n"
                         "print('defaultdict='+type(dd).__name__)"))))))
    (testing "a dict subclass is not flattened into a plain dict"
      (is (= "Counter 2"
             (ran session
                  (str "c = Counter('aab')\n" "print(type(c).__name__, c.most_common(1)[0][1])")))))
    (testing "a native set persists as a set, and stays mutable, ACROSS blocks"
      ;; Each block settles its own top-level values, so a container that
      ;; survives two blocks has been through `__vis_pyify__` twice.
      (ran session "acc = set()\nacc.add('a')")
      (is (= "kind=set vals=['a', 'b']"
             (ran session
                  (str "acc.add('b'); acc.add('a')\n"
                       "print('kind='+type(acc).__name__, 'vals='+str(sorted(acc)))")))))
    (testing "settle hands back the SAME object, never a rebuilt copy"
      ;; Rebuilding a native list would break aliasing silently: `alias` would be
      ;; a snapshot, and a later `append` on the original would never show up.
      (ran session "xs = []\nalias = xs")
      (is (= "True [1]" (ran session "xs.append(1)\nprint(alias is xs, alias)"))))))

(harness/defbuilt-test
  pathlike-argument-boundary-test
  (let [seen
        (atom [])

        session
        (harness/tool-session {"pathlike_probe" (fn [args]
                                                  (swap! seen conj args)
                                                  {"ok" true})})

        probe
        (fn [code]
          (reset! seen [])
          (ran session code))]

    (testing "a Path argument reaches the tool as its filesystem string"
      (probe "pathlike_probe(Path('/tmp/vis/q.clj'))")
      (is (= [["/tmp/vis/q.clj"]] @seen)))
    (testing "Paths convert at every depth of an options dict"
      (probe (str "pathlike_probe({'paths': [Path('/tmp/vis/a.clj'), '/tmp/vis/b.clj'],\n"
                  "                'path': Path('/tmp/vis')})"))
      (is (= [[{"paths" ["/tmp/vis/a.clj" "/tmp/vis/b.clj"] "path" "/tmp/vis"}]] @seen)))
    (testing "every os.PathLike answers the same duck-type, not just pathlib"
      (probe (str "class VisTestPathLike:\n" "    def __fspath__(self):\n"
                  "        return '/tmp/vis/duck.clj'\n" "pathlike_probe(VisTestPathLike())"))
      (is (= [["/tmp/vis/duck.clj"]] @seen)))
    (testing "a refusing __fspath__ leaves the value alone instead of failing the call"
      ;; A path-like whose `__fspath__` raises is not a path: the call must not
      ;; fail over it, and the argument must not be turned into one. It crosses
      ;; as its `str` — the honest limit of a text boundary — never as the
      ;; filesystem string it refused to answer.
      (is (= "survived"
             (probe (str "class VisTestBadPathLike:\n"
                         "    def __fspath__(self):\n" "        raise ValueError('no path here')\n"
                         "pathlike_probe(VisTestBadPathLike())\n" "print('survived')"))))
      (is (= 1 (count @seen)))
      (is (str/includes? (str (ffirst @seen)) "VisTestBadPathLike")))))

;; Regression Blockether/vis#289: a record crosses back to a tool as its fields, never as its repr.
;; Regression Blockether/vis#427: a record also names its class, at any depth, and a
;; SimpleNamespace crosses as its attributes, never as its repr.
(harness/defbuilt-test
  record-argument-boundary-test
  (let [seen
        (atom [])

        session
        (harness/tool-session {"ci.trigger" (fn [_]
                                              {"__vis_object__" "TriggerResult"
                                               "__vis_attrs__" {"http_code" 201
                                                                "job_path" "a/b"
                                                                "jobs" [{"__vis_object__" "Job"
                                                                         "__vis_attrs__" {"number"
                                                                                          7}}]}})
                               "record_probe" (fn [args]
                                                (swap! seen conj args)
                                                {"ok" true})})

        probe
        (fn [code]
          (reset! seen [])
          (ran session code))

        record
        {"__vis_object__" "TriggerResult"
         "__vis_attrs__" {"http_code" 201
                          "job_path" "a/b"
                          "jobs" [{"__vis_object__" "Job" "__vis_attrs__" {"number" 7}}]}}]

    (testing "a record one tool answered reaches the next tool as its class name and fields"
      (probe "result = await ci.trigger()\nawait record_probe(result)")
      (is (= [[record]] @seen)))
    (testing "a record keeps its fields inside an options dict and as a keyword argument"
      (probe "await record_probe({'result': result}, again=result)")
      (is (= [[{"result" record} {"again" record}]] @seen)))
    (testing "a dataclass the model built crosses as its public, set fields"
      (probe (str "import dataclasses\n" "@dataclasses.dataclass\n"
                  "class VisTestJob:\n" "    number: int\n"
                  "    paths: list\n" "    _cache: dict = dataclasses.field(default_factory=dict)\n"
                  "    later: int = dataclasses.field(init=False)\n"
                  "await record_probe(VisTestJob(7, [Path('/tmp/vis/q.clj')]))"))
      (is (= [[{"__vis_object__" "VisTestJob"
                "__vis_attrs__" {"number" 7 "paths" ["/tmp/vis/q.clj"]}}]]
             @seen)))
    (testing "a SimpleNamespace crosses as its public attributes, nested records included"
      (probe (str
               "import types\n"
               "await record_probe([types.SimpleNamespace(id='a', job=VisTestJob(8, []), _x=1)])"))
      (is (= [[[{"id" "a"
                 "job" {"__vis_object__" "VisTestJob" "__vis_attrs__" {"number" 8 "paths" []}}}]]]
             @seen)))
    (testing "a dataclass class is not a record: it still crosses as its str"
      (probe "await record_probe(VisTestJob)")
      (is (= 1 (count @seen)))
      (is (string? (ffirst @seen)))
      (is (str/includes? (str (ffirst @seen)) "VisTestJob")))))
