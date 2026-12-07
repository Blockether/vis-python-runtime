(ns com.blockether.vis-python-runtime.sources-test
  "Where a packaged artifact's Python comes from.

   The runtime resolves its sources the way it resolves the cdylib: a checkout
   uses the files where they lie, anything packaged is extracted once per
    source digest. Both shapes are built here out of a temporary directory and a
   temporary jar, so neither needs a published artifact to be proven."
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [clojure.test :refer [deftest is testing]])
  (:import [com.blockether.vispython Sources]
           [java.net URL URLClassLoader]
           [java.nio.file Files Path]
           [java.nio.file.attribute FileAttribute]
           [java.util.jar JarEntry JarOutputStream]))

(def ^:private listed ["vis-python/vis_runtime.py" "vis-python/auto_imports.py"])

(defn- temp-dir
  [prefix]
  (.toAbsolutePath (Files/createTempDirectory prefix (make-array FileAttribute 0))))

(defn- write!
  [^Path root entry text]
  (let [file (io/file (str root) entry)]
    (io/make-parents file)
    (spit file text)
    file))

(defn- manifest [] (str (str/join "\n" listed) "\n"))

(deftest tracked-source-manifest-covers-every-shipped-module-test
  (testing "a git dependency is self-describing before a jar is built"
    (let [resources
          (io/file "resources")

          expected
          (->> ["vis-python"]
               (mapcat #(file-seq (io/file resources %)))
               (filter #(and (.isFile ^java.io.File %)
                             (str/ends-with? (.getName ^java.io.File %) ".py")))
               (map #(-> (str (.relativize (.toPath resources) (.toPath ^java.io.File %)))
                         (str/replace java.io.File/separator "/")))
               sort
               vec)

          actual
          (->> (slurp (io/file resources Sources/MANIFEST))
               str/split-lines
               (remove str/blank?)
               vec)]

      (is (= expected actual)
          "resources/vis-python-runtime/SOURCES must change with the shipped Python tree"))))

(defn- exploded
  "A classpath DIRECTORY holding the manifest and every file it names."
  []
  (let [root (temp-dir "vis-sources-dir")]
    (write! root Sources/MANIFEST (manifest))
    (doseq [entry listed]
      (write! root entry (str "# " entry)))
    root))

(defn- jarred
  "A classpath jar with a source manifest and optional source entries."
  ([] (jarred "" {}))
  ([suffix] (jarred suffix {}))
  ([suffix {:keys [omit-sources? legacy?]}]
   (let [root
         (temp-dir "vis-sources-jar")

         file
         (io/file (str root) "sources.jar")

         entries
         (mapv (fn [entry]
                 [entry (str "# " entry suffix)])
               listed)

         signature
         (java.security.MessageDigest/getInstance "SHA-256")]

     (doseq [[entry body] entries]
       (.update signature (.getBytes ^String (str entry "\u0000" body "\u0000") "UTF-8")))
     (let [manifest (cond-> (manifest)
                      (not legacy?)
                      (str "sha256 vis-python "
                           (.formatHex (java.util.HexFormat/of) (.digest signature))
                           "\n"))]
       (with-open [out (JarOutputStream. (io/output-stream file))]
         (doseq [[entry text] (cons [Sources/MANIFEST manifest] (when-not omit-sources? entries))]
           (.putNextEntry out (JarEntry. entry))
           (.write out (.getBytes ^String text "UTF-8"))
           (.closeEntry out))))
     file)))

(defn- loader
  "A classloader over one classpath entry, isolated from this JVM's own."
  [thing]
  (URLClassLoader. (into-array URL [(.toURL (.toURI (io/file (str thing))))])
                   (ClassLoader/getPlatformClassLoader)))

(deftest exploded-classpath-is-used-in-place-test
  (testing "a directory on the classpath is imported from where it lies"
    (let [root
          (exploded)

          cache
          (temp-dir "vis-sources-cache")

          roots
          (Sources/roots (loader (str root "/")) cache)]

      (is (= [(str root "/vis-python")] roots))
      (is (empty? (seq (.listFiles (io/file (str cache)))))
          "nothing is copied when the files are already files"))))

(deftest jarred-classpath-is-extracted-once-test
  (testing "a jar is extracted under the cache, and the second start reuses it"
    (let [jar
          (jarred)

          cache
          (temp-dir "vis-sources-cache")

          roots
          (Sources/roots (loader jar) cache)]

      (is (str/starts-with? (first roots) (str cache java.io.File/separator)))
      (is (str/ends-with? (first roots) "/vis-python"))
      (is (= "# vis-python/auto_imports.py" (slurp (io/file (first roots) "auto_imports.py"))))
      (testing "the marker prevents rewriting an already extracted source tree"
        (spit (io/file (first roots) "auto_imports.py") "# edited")
        (is (= roots (Sources/roots (loader jar) cache)))
        (is (= "# edited" (slurp (io/file (first roots) "auto_imports.py"))))))))

(deftest changed-sources-do-not-reuse-a-version-cache-test
  ;; Blockether/vis#194: a guest-only dependency update keeps the native ABI version.
  (let [cache (temp-dir "vis-sources-revision")]
    (with-open [old-loader (loader (jarred))
                new-loader (loader (jarred "\n# updated"))]

      (let [old-roots (Sources/roots old-loader cache)
            new-roots (Sources/roots new-loader cache)]

        (is (not= old-roots new-roots))
        (is (= "# vis-python/auto_imports.py\n# updated"
               (slurp (io/file (first new-roots) "auto_imports.py")))))
      (is (= "# vis-python/auto_imports.py"
             (slurp (io/file (first (Sources/roots old-loader cache)) "auto_imports.py")))))))

(deftest complete-packaged-cache-does-not-read-source-entries-test
  (let [cache (temp-dir "vis-sources-warm")]
    (with-open [cold (loader (jarred "" {:legacy? true}))
                warm (loader (jarred "" {:omit-sources? true}))]

      ;; The legacy extraction computes the same content address. The warm test jar
      ;; omits the entries so any accidental source read fails the test.
      (let [[root :as roots] (Sources/roots cold cache)]
        (is (= roots (Sources/roots warm cache)))
        (is (= "# vis-python/auto_imports.py" (slurp (io/file root "auto_imports.py"))))))))

(deftest incomplete-extraction-is-repaired-test
  (let [cache (temp-dir "vis-sources-incomplete")]
    (with-open [classloader (loader (jarred))]
      (let [[root :as roots] (Sources/roots classloader cache)
            marker (io/file (io/file root "..") "vis-python.complete")
            source (io/file root "auto_imports.py")]

        (io/delete-file marker)
        (spit source "# incomplete")
        (is (= roots (Sources/roots classloader cache)))
        (is (= "# vis-python/auto_imports.py" (slurp source)))))))

(deftest no-manifest-answers-nothing-test
  (testing "an artifact that ships no Python contributes no import directory"
    (is (empty? (Sources/roots (loader (temp-dir "vis-sources-empty")) (temp-dir "vis-cache"))))))

(deftest without-the-manifest-nothing-is-claimed-test
  (testing "a classpath entry that ships no manifest contributes no root, however it is shaped"
    ;; The manifest is TRACKED, so every real shape carries it - a checkout, a
    ;; git dependency, a :local/root, a jar, an image. Guessing at directory
    ;; names for a shape that does not exist is how a host's own
    ;; `resources/vis-python/` gets imported in place of ours.
    (let [root (temp-dir "vis-sources-nomanifest")]
      (doseq [entry listed]
        (write! root entry (str "# " entry)))
      (is (empty? (Sources/roots (loader (str root "/")) (temp-dir "vis-cache")))))))

;; The host embedding this library carries a directory of the same name, and
;; its own resources come FIRST on the classpath.
(deftest a-hosts-own-directories-are-not-mistaken-for-ours-test
  (testing "the roots are taken from the directory holding the manifest, not from the name"
    ;; The host's copy comes FIRST on the classpath and is named identically, so
    ;; a lookup by name answers with it. The manifest is what only this library
    ;; ships, and every entry is addressed relative to it.
    (let [host
          (temp-dir "vis-sources-host")

          ours
          (temp-dir "vis-sources-ours")]

      (write! host "vis-python/auto_imports.py" "# the host's own copy")
      (write! ours Sources/MANIFEST (manifest))
      (doseq [entry listed]
        (write! ours entry (str "# " entry)))
      (let [urls
            (into-array URL (map #(.toURL (.toURI (io/file (str % "/")))) [host ours]))

            found
            (Sources/roots (URLClassLoader. urls (ClassLoader/getPlatformClassLoader))
                           (temp-dir "vis-cache"))]

        (is (= [(str ours "/vis-python")] found))))))

;; The same shadowing hazard as above, but for a PACKAGED artifact: the entries
;; are addressed from the manifest, so a host directory earlier on the classpath
;; cannot supply them.
(deftest a-jar-is-read-beside-its-own-manifest-test
  (testing "a host's same-named files are not extracted in place of ours"
    (let [host
          (temp-dir "vis-sources-host-jar")

          jar
          (jarred)

          cache
          (temp-dir "vis-cache")]

      (with-open [classloader (URLClassLoader. (into-array URL
                                                           [(.toURL (.toURI (io/file (str host
                                                                                          "/"))))
                                                            (.toURL (.toURI (io/file (str jar))))])
                                               (ClassLoader/getPlatformClassLoader))]
        (let [roots (Sources/roots classloader cache)]
          (is (= "# vis-python/auto_imports.py"
                 (slurp (io/file (first roots) "auto_imports.py")))))))))

(deftest release-workflow-uploads-the-built-jar-test
  (testing "the release job names the versionless jar emitted by build/jar"
    (is (str/includes? (slurp ".github/workflows/release.yml")
                       "path: target/vis-python-runtime.jar"))))

(defn- job-text
  "The text of the job that builds macOS: no cache may be saved on the local Mac."
  [body]
  (let [start (or (str/index-of body "\n  darwin:") (str/index-of body "\n  native:"))]
    (subs body start (str/index-of body "\n\n  " (inc start)))))

(deftest workflows-build-macos-on-the-local-mac-test
  (testing "every macOS job runs on the local Mac in its own folders"
    (doseq [path
            [".github/workflows/ci.yml" ".github/workflows/release.yml"]

            :let [body
                  (slurp path)]]

      (is (str/includes? body "[self-hosted, macOS, ARM64, vis-macos-arm64]") path)
      (is (not (str/includes? body "macos-26")) path)
      (is (str/includes? body "echo \"HOME=$base/home\"") path)
      (is (str/includes? body "echo \"TMPDIR=$base/tmp\"") path)
      (is (not (str/includes? (job-text body) "cache")) path)))
  (testing "a pull request from a fork never runs on the local Mac"
    (is (str/includes? (slurp ".github/workflows/ci.yml")
                       "github.event.pull_request.head.repo.full_name == github.repository"))))

(deftest linux-builds-target-ubuntu-22-test
  ;; Ubuntu 22.04 users could not load libvispython built against glibc 2.38+.
  (doseq [path
          [".github/workflows/ci.yml" ".github/workflows/release.yml"]

          :let [body
                (slurp path)]]

    (is (str/includes? body "platform: linux-x64, os: ubuntu-22.04") path)
    (is (str/includes? body "platform: linux-arm64, os: ubuntu-22.04-arm") path)
    (is (str/includes? body "VIS_PYTHON_NATIVE_PATH=\"$PWD/target/archive-check-") path)
    (is (str/includes? body "clojure -M:test -n com.blockether.vis-python-runtime.worker-test")
        path))
  (is (str/includes? (slurp "scripts/verify-platform-archive.sh")
                     "scripts/check-linux-abi.sh\" \"$unpacked")))
