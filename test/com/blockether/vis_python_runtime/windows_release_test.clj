(ns com.blockether.vis-python-runtime.windows-release-test
  "CI and releases build windows-x64 and windows-arm64. Vis ships the session package of
   both on Windows."
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [clojure.test :refer [deftest is testing]])
  (:import [java.io PushbackReader]))

(defn- build-definitions
  []
  (with-open [reader (PushbackReader. (io/reader "build.clj"))]
    (into {}
          (keep (fn [form]
                  (when (and (seq? form) (= 'def (first form))) [(second form) (last form)])))
          (take-while #(not= ::eof %) (repeatedly #(read reader false ::eof))))))

(deftest windows-archive-contract-test
  (let [definitions (build-definitions)]
    (is (contains? (get definitions 'native-platforms) "windows-x64"))
    (is (contains? (get definitions 'worker-platforms) "windows-x64"))
    (is (= ["vispython.dll"] (get-in definitions ['native-libs "windows-x64"])))
    (is (contains? (get definitions 'native-platforms) "windows-arm64"))
    (is (= ["vispython.dll"] (get-in definitions ['native-libs "windows-arm64"])))
    (is (not (contains? (get definitions 'worker-platforms) "windows-arm64"))
        "GraalVM CE has no windows-arm64 build"))
  (testing "Unix archives also keep only the Python library"
    (doseq [[platform libraries]
            (get (build-definitions) 'native-libs)

            :when (not (str/starts-with? platform "windows-"))]

      (is (= 1 (count libraries)))
      (is (str/starts-with? (first libraries) "libvispython.")))))

(defn- active-job
  "The active job `name` of a workflow, up to the next top-level job or comment."
  [source name]
  ;; A Windows checkout can have CRLF line ends.
  (some->> (str/split (str/replace source "\r\n" "\n") #"(?m)^(?=  [a-z][a-z0-9-]*:$|  #)")
           (filter #(str/starts-with? % (str "  " name ":\n")))
           first))

(def ^:private windows-jobs
  {"windows-x64" {:runner "windows-2025" :worker? true}
   "windows-arm64" {:runner "windows-11-arm" :worker? false}})

(deftest windows-build-and-release-test
  (doseq [path
          [".github/workflows/ci.yml" ".github/workflows/release.yml"]

          [platform {:keys [runner worker?]}]
          windows-jobs

          :let [job
                (active-job (slurp path) platform)]]

    (is (some? job) (str path ": an active " platform " job"))
    (when job
      (is (str/includes? job (str "runs-on: " runner)) path)
      ;; CI 104381155286 reported the old action's deprecated Node 20 runtime.
      (is (not (str/includes? job "ilammy/msvc-dev-cmd"))
          (str path ": no deprecated Node setup action"))
      (if worker?
        (is (str/includes? job "./.github/actions/setup-graalvm-25") path)
        ;; GraalVM CE has no Windows arm64 build. A stock arm64 JDK runs the tests.
        (do (is (not (str/includes? job "setup-graalvm")) path)
            (is (str/includes? job "architecture: aarch64") path)))
      (is (= worker? (str/includes? job "clojure -T:build worker-image")) path)
      (let [setup
            (str/index-of job "./scripts/setup-msvc.ps1")

            native-build
            (str/index-of job "./native/vispython/build.ps1")]

        (is (and setup native-build (< setup native-build))
            (str path ": configure MSVC before native compilation")))
      ;; CI 34870999620 had no downloadable Windows job log after cancellation.
      ;; Separate steps expose the active phase even when the runner stops reporting.
      (doseq [command ["./scripts/setup-rust.ps1" "./native/vispython/build.ps1"
                       "clojure -T:build javac" "./scripts/test-windows.ps1"
                       (str "clojure -T:build platform-archive :platform " platform)
                       (str "./scripts/verify-platform-archive.ps1 -Platform " platform)
                       "./scripts/test-windows-package.ps1"]]
        (is (re-find (re-pattern (str "(?m)^      - name: [^\n]+\n        run: "
                                      (java.util.regex.Pattern/quote command)
                                      "$"))
                     job)
            (str path ": independently observable phase for " command)))
      (is (= 2 (count (re-seq #"\./scripts/test-windows\.ps1" job)))
          (str path ": execute before and after archive extraction"))
      (is (re-find (re-pattern
                     (str
                       "(?s)\\$env:VIS_PYTHON_NATIVE_PATH = \\(Resolve-Path 'target/archive-check-"
                       platform
                       "'\\)\\.Path\\s+\\./scripts/test-windows\\.ps1"))
                   job)
          (str path ": rerun with the extracted native libraries"))))
  (doseq [platform (keys windows-jobs)]
    (is (str/includes? (active-job (slurp ".github/workflows/release.yml") platform)
                       (str "path: target/vis-python-runtime-" platform "-*.tar.gz"))))
  (let [workflow (slurp ".github/workflows/release.yml")]
    (is (str/includes? workflow "needs: [check, native, jar, windows-arm64, windows-x64]")
        "publication waits for each platform")
    (is (str/includes? workflow "clojure -X:docs"))
    (is (str/includes? workflow "clojure -M:docs:test -d doc -n runtime-docs-test"))
    (is (str/includes? workflow "target/vis-python-runtime-api-docs-*.zip"))
    (is (str/includes? workflow "target/vis-python-runtime-*-javadoc.jar"))))

(deftest windows-package-build-runs-without-a-posix-shell-test
  ;; Dry run 47852396354: the x64 Git bash crashed under emulation on Windows arm64.
  (let [script (slurp "scripts/test-windows-package.ps1")]
    (is (str/includes? script "build-package.py"))
    (is (not (re-find #"(?i)bash" script)))))

(deftest windows-build-inputs-are-pinned-test
  (doseq [[path name] [[".cpython-version" "CPYTHON_SHA256_WINDOWS_X64"]
                       [".cpython-version" "CPYTHON_SHA256_OVERLAPPED"]
                       [".cpython-version" "CPYTHON_SHA256_OVERLAPPED_CLINIC"]
                       [".cpython-version" "CPYTHON_SHA256_WINDOWS_ARM64"]
                       [".uv-version" "UV_SHA256_WINDOWS_X64"]
                       [".uv-version" "UV_SHA256_WINDOWS_ARM64"]
                       [".graalvm-version" "GRAAL_SHA256_windows_x64"]]]
    (is (re-find (re-pattern (str "(?m)^" name "=\"?[0-9a-f]{64}\"?$")) (slurp path)) path)))

(deftest windows-test-diagnostics-gate-test
  (let [script (slurp "scripts/test-windows.ps1")]
    (is (= 2 (count (re-seq #"-M:test:test-diagnostics" script)))
        "The embedded native boundary and shared suites retain the watchdog")
    ;; ClojureTools treats a splatted -M option as a clojure.main filename.
    (is (re-find #"(?m)^\s*& clojure -M:test:test-diagnostics @testArguments\s*$" script)
        "Pass the CLI alias directly and splat only test-runner arguments")
    (doseq [namespace ["com.blockether.vis-python-runtime.asyncio-test"
                       "com.blockether.vis-python-runtime.test-diagnostics-test"
                       "com.blockether.vis-python-runtime.windows-native-test"]]
      (is (str/includes? script namespace) namespace))
    (is (str/includes? (slurp "deps.edn") "com.blockether.vis-python-runtime.test-diagnostics"))))
