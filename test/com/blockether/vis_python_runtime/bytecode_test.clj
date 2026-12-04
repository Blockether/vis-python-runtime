(ns com.blockether.vis-python-runtime.bytecode-test
  "Where compiled bytecode goes.

   CPython caches what it compiles beside the source, in `__pycache__`. For a
   VENDORED interpreter that is the wrong place three times over: the tree is
   shipped and hashed, it may be read-only, and the bytecode nearly doubles it
   on disk (measured on darwin-arm64: 11.8 MB of .pyc against 18.4 MB of stdlib
   source) while being invalid the moment the artifact moves. So the artifact
   ships none and the interpreter starts with a `pycache_prefix` under the
   user's own directory: the first run compiles what it imports, every run after
   that imports at cached speed, and the shipped tree never changes.

   Under confinement that prefix is writable - it is the interpreter's cache,
   not the guest's data. A refusal there would not break an import, because the
   import machinery swallows the PermissionError; it would silently pay the
   compile on every run, which is exactly the cost this file exists to prove is
   paid once."
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [clojure.test :refer [is testing use-fixtures]]
            [com.blockether.vis-python-runtime :as runtime]
            [com.blockether.vis-python-runtime.harness :as harness :refer
             [block confined-session temp-dir]]))

(use-fixtures :each
              (fn [run]
                (try (run)
                     (finally
                       ;; A confined interpreter would refuse the next namespace's imports.
                       (when harness/built? (runtime/confine! [] []))
                       (harness/close-sessions!)))))

(harness/defbuilt-test
  shipped-tree-carries-no-bytecode-test
  (testing "the vendored interpreter ships no bytecode"
    (let [{:keys [source path]}
          (runtime/resolve-library)

          home
          (runtime/resolve-python-home)

          built
          (.getCanonicalPath (io/file (.getParentFile (io/file path)) "python"))]

      ;; Only the tree that this checkout built is the artifact. A named library or
      ;; VIS_PYTHON_HOME can select an installation where a direct interpreter run
      ;; wrote bytecode.
      (if (or (not= :resource source) (and home (not= built (.getCanonicalPath (io/file home)))))
        (println "SKIP shipped-tree-carries-no-bytecode-test -"
                 (or home path)
                 "is not the tree that this checkout built; unset"
                 runtime/native-path-env
                 "and VIS_PYTHON_HOME")
        (when home
          (let [cached (into []
                             (comp (filter #(or (= "__pycache__" (.getName ^java.io.File %))
                                                (str/ends-with? (.getName ^java.io.File %) ".pyc")))
                                   (map str)
                                   (take 3))
                             (file-seq (io/file home)))]
            (is (empty? cached)
                (str "the artifact carries bytecode it should compile on the host instead: "
                     (str/join ", " cached)))))))))

(harness/defbuilt-test
  prefix-is-in-force-test
  (let [{:keys [pycache-prefix]}
        (runtime/initialize!)

        session
        (harness/block-session)]

    (testing "the running interpreter caches where the host said, not beside the source"
      (is (= pycache-prefix (runtime/eval-str session "__import__('sys').pycache_prefix"))))
    (testing "and the default is the user's own directory"
      (when-not (System/getenv runtime/pycache-prefix-env)
        (is (str/ends-with? (str pycache-prefix) "/.vis/python/pycache"))))))

(harness/defbuilt-test
  cached-bytecode-lands-in-the-prefix-test
  (let [{:keys [pycache-prefix]}
        (runtime/initialize!)

        source-dir
        (temp-dir "vis-bytecode")

        module
        (str "vis_bytecode_probe_" (System/nanoTime))

        session
        (confined-session [source-dir] [])]

    (spit (io/file source-dir (str module ".py")) "VALUE = 42\n")
    (testing "a module a confined block imports is compiled and answered"
      (is (= "42"
             (str/trim (str (:stdout (block session
                                            (str "import sys\n"
                                                 "sys.path.insert(0, "
                                                 (pr-str source-dir)
                                                 ")\n"
                                                 "import "
                                                 module
                                                 "\n"
                                                 "print("
                                                 module
                                                 ".VALUE)"))))))))
    (testing "the cache went to the prefix, and no __pycache__ appeared beside the source"
      (is (not (.exists (io/file source-dir "__pycache__"))))
      (is (some #(str/includes? (str %) module)
                (file-seq (io/file pycache-prefix (subs source-dir 1))))))
    (testing "the cache is part of the policy in force, so the answer counts it"
      ;; The host named no writable root at all; the roots the library adds for
      ;; the interpreter to stay usable are the whole of that count.
      (is (pos? (:write (runtime/confine! [source-dir] [])))))))

;; Perf pass 2026-11 (Vis session start): each new sandbox or extension process parsed,
;; rewrote and compiled the 213 KB runtime again, 100-300 ms before its first block.
(harness/defbuilt-test
  compiled-runtime-is-reused-by-a-fresh-process-test
  (runtime/initialize!)
  (let [session
        (confined-session [] [])

        probe
        (str "import os, sys, vis_runtime\n" "module = vis_runtime.SANDBOX_MODULE\n"
             "vis_runtime._MODULE_CODE.clear()\n" "first = vis_runtime.module_code(module)\n"
             "origin = vis_runtime.importlib.util.find_spec(module).origin\n"
             "with open(origin, 'rb') as handle:\n"
             "    path = vis_runtime._code_cache_path(module, origin, handle.read())\n"
             "folder, name = os.path.split(path)\n"
             "stem = name.rsplit('.', 2)[0] + '.'\n"
             "kept = [n for n in os.listdir(folder) if n.startswith(stem)]\n"
             "vis_runtime._MODULE_CODE.clear()\n" "rewrite = vis_runtime._pin_builtin_reads\n"
             "def refuse(tree):\n" "    raise AssertionError('the runtime was parsed again')\n"
             "vis_runtime._pin_builtin_reads = refuse\n" "try:\n"
             "    second = vis_runtime.module_code(module)\n" "finally:\n"
             "    vis_runtime._pin_builtin_reads = rewrite\n"
             "print(len(kept), second.co_filename == first.co_filename)")]

    (testing "a confined process keeps one compiled runtime and a fresh one reads it back"
      (is (= {:stdout "1 True\n" :error nil} (block session probe))))))

;; Perf pass 2026-11: the sandbox and the extension worker read the runtime from two
;; paths, and each write pruned the other path's file, so neither process kept a hit.
(harness/defbuilt-test
  compiled-code-of-two-source-paths-coexists-test
  (let [session
        (harness/block-session)

        probe
        (str "import os, vis_runtime\n"
             "code = compile('VALUE = 1', 'probe', 'exec')\n"
             "paths = [vis_runtime._code_cache_path('vis_probe', origin, b'VALUE = 1')\n"
             "         for origin in ('/one/vis_probe.py', '/two/vis_probe.py')]\n"
             "for path in paths:\n"
             "    vis_runtime._write_cached_code(path, code)\n"
             "print([os.path.exists(path) for path in paths])\n"
             "for path in paths:\n" "    os.remove(path)")]

    (testing "writing the code of one source path keeps the code of the other"
      (is (= {:stdout "[True, True]\n" :error nil} (block session probe))))))
