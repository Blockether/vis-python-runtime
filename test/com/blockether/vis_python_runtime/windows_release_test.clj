(ns com.blockether.vis-python-runtime.windows-release-test
  "CI and releases build windows-arm64. The windows-x64 recipe remains available, but CI and
   releases exclude it."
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

(deftest windows-build-and-release-gates-test
  (doseq [path
          [".github/workflows/ci.yml" ".github/workflows/release.yml"]

          :let [source
                (slurp path)

                active
                (str/join "\n"
                          (remove #(str/starts-with? (str/trim %) "#") (str/split-lines source)))

                workflow
                (str/replace source #"(?m)^# " "")]]

    (is (not (re-find #"(?m)^  windows:" active))
        (str path ": Windows remains disabled until platform support is complete"))
    (is (not (str/includes? active "runs-on: windows-2022")) path)
    (is (str/includes? workflow "runs-on: windows-2022") path)
    ;; CI 104381155286 reported the old action's deprecated Node 20 runtime.
    (is (not (str/includes? workflow "ilammy/msvc-dev-cmd"))
        (str path ": no deprecated Node setup action"))
    (let [setup
          (str/index-of workflow "./scripts/setup-msvc.ps1")

          native-build
          (str/index-of workflow "./native/vispython/build.ps1")]

      (is (and setup native-build (< setup native-build))
          (str path ": configure MSVC before native compilation")))
    (doseq [command ["./native/vispython/build.ps1" "clojure -T:build worker-image"
                     "./scripts/verify-platform-archive.ps1" "target/archive-check-windows-x64"
                     "./scripts/test-windows.ps1"]]
      (is (str/includes? workflow command) (str path ": " command)))
    ;; CI 34870999620 had no downloadable Windows job log after cancellation.
    ;; Separate steps expose the active phase even when the runner stops reporting.
    (doseq [command ["./native/vispython/build.ps1" "clojure -T:build javac"
                     "clojure -T:build worker-image" "./scripts/test-windows.ps1"
                     "clojure -T:build platform-archive :platform windows-x64"
                     "./scripts/verify-platform-archive.ps1"]]
      (is (re-find (re-pattern (str "(?m)^      - name: [^\n]+\n        run: "
                                    (java.util.regex.Pattern/quote command)
                                    "$"))
                   workflow)
          (str path ": independently observable phase for " command)))
    (is (= 4 (count (re-seq #"\./scripts/test-windows\.ps1" workflow)))
        (str path ": execute before and after archive extraction, on x64 and arm64"))
    (is
      (re-find
        #"(?s)\$env:VIS_PYTHON_NATIVE_PATH = \(Resolve-Path 'target/archive-check-windows-x64'\)\.Path\s+\./scripts/test-windows\.ps1"
        workflow)
      (str path ": rerun with the extracted native libraries"))
    (is (str/includes? workflow "clojure -X:docs") path)
    (is (str/includes? workflow "clojure -M:docs:test -d doc -n runtime-docs-test") path)
    (is (str/includes? workflow "target/vis-python-runtime-api-docs-*.zip") path)
    (is (str/includes? workflow "target/vis-python-runtime-*-javadoc.jar") path))
  (is (str/includes? (slurp ".github/workflows/release.yml")
                     "needs: [check, native, jar, windows-arm64]")
      "publication waits for supported platforms and API documentation, not windows-x64"))

(defn- active-job
  "The active job `name` of a workflow, up to the next top-level job or comment."
  [source name]
  ;; A Windows checkout can have CRLF line ends.
  (some->> (str/split (str/replace source "\r\n" "\n") #"(?m)^(?=  [a-z][a-z0-9-]*:$|  #)")
           (filter #(str/starts-with? % (str "  " name ":\n")))
           first))

(deftest windows-arm64-build-and-release-test
  (doseq [path
          [".github/workflows/ci.yml" ".github/workflows/release.yml"]

          :let [job
                (active-job (slurp path) "windows-arm64")]]

    (is (some? job) (str path ": an active windows-arm64 job"))
    (when job
      (is (str/includes? job "runs-on: windows-11-arm") path)
      ;; GraalVM CE has no Windows arm64 build. A stock arm64 JDK runs the tests.
      (is (not (str/includes? job "setup-graalvm")) path)
      (is (not (str/includes? job "worker-image")) path)
      (is (str/includes? job "architecture: aarch64") path)
      (let [setup
            (str/index-of job "./scripts/setup-msvc.ps1")

            native-build
            (str/index-of job "./native/vispython/build.ps1")]

        (is (and setup native-build (< setup native-build))
            (str path ": configure MSVC before native compilation")))
      (doseq [command ["./scripts/setup-rust.ps1" "./native/vispython/build.ps1"
                       "clojure -T:build javac" "./scripts/test-windows.ps1"
                       "clojure -T:build platform-archive :platform windows-arm64"
                       "./scripts/verify-platform-archive.ps1 -Platform windows-arm64"
                       "./scripts/test-windows-package.ps1"]]
        (is (re-find (re-pattern (str "(?m)^      - name: [^\n]+\n        run: "
                                      (java.util.regex.Pattern/quote command)
                                      "$"))
                     job)
            (str path ": independently observable phase for " command)))
      (is
        (re-find
          #"(?s)\$env:VIS_PYTHON_NATIVE_PATH = \(Resolve-Path 'target/archive-check-windows-arm64'\)\.Path\s+\./scripts/test-windows\.ps1"
          job)
        (str path ": rerun with the extracted native libraries"))))
  (is (str/includes? (active-job (slurp ".github/workflows/release.yml") "windows-arm64")
                     "path: target/vis-python-runtime-windows-arm64-*.tar.gz")))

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
