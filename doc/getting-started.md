# Get started with Java or Clojure

Use vis-python-runtime to run CPython and native Python packages in a JVM process.
The platform archive supplies CPython separately from the JVM jar. No system
Python installation is necessary.

## Get a matching runtime

Use **JDK 22 or newer**. Build and release checks use JDK 25. Select a platform
archive for your operating system and CPU. Download these assets from the same
[release](https://github.com/Blockether/vis-python-runtime/releases):

- `vis-python-runtime.jar` — Java classes, the Clojure API, and Python runtime sources.
- `vis-python-runtime-<platform>-<version>.tar.gz` — the native bridge and Python tree.
- The documentation ZIP — this guide, Java and Clojure references,
  and a runnable Java example. Extract it. Open `index.html`. The Java reference
  includes a search box.

Released platform tags are `linux-x64`, `linux-arm64`, `darwin-x64`,
`darwin-arm64`, and `windows-arm64`. The `darwin-x64` and `windows-arm64`
archives have no native worker. Linux requires glibc 2.35 or newer. On WSL2,
use the matching Linux archive. On Windows on Arm, keep `vispython.dll` and the
`python/` tree together.

Windows x64: no release archive. For the Windows examples, build the runtime from
source on Windows 11 x64 or Windows Server 2022 x64. Keep `vispython.dll`, the
native worker, and the `python/` tree together.
Read [embedding and confinement](embedding.md) before running untrusted code.

Start the JVM with `--enable-native-access=ALL-UNNAMED` for JDK Foreign Function
& Memory calls. This JVM option does not change Python policy.

## Java: run an expression

```java
import com.blockether.vispython.Interpreter;
import com.blockether.vispython.Native;
import java.util.List;

public class HelloPython {
    public static void main(String[] args) {
        Native.use(args[0]); // Unpacked platform archive directory
        Interpreter.initialize(List.of(), Interpreter.DEFAULT, Interpreter.DEFAULT, null);
        try {
            Interpreter.exec("example", "values = [1, 2, 3]");
            System.out.println(Interpreter.eval("example", "sum(values)"));
        } finally {
            Interpreter.closeSession("example");
        }
    }
}
```

Save this as `HelloPython.java`. On Linux or macOS:

```sh
javac -cp vis-python-runtime.jar HelloPython.java
java --enable-native-access=ALL-UNNAMED -cp .:vis-python-runtime.jar HelloPython /path/to/runtime
```

In Windows PowerShell, use a semicolon between classpath entries and quote paths
that contain spaces:

```powershell
javac -cp vis-python-runtime.jar HelloPython.java
java --enable-native-access=ALL-UNNAMED -cp ".;vis-python-runtime.jar" HelloPython "C:\runtime"
```

The `java` command prints `6` on each platform. This example runs trusted code
without confinement. The last initialization argument is `null`, which omits the
shared package directory. Pass `Interpreter.DEFAULT` to use the default package
path.

## Clojure: use the same interpreter

Add the library as a tools.deps git dependency using the exact commit from your
chosen release. There is no Clojars runtime artifact:

```clojure
{:deps {com.blockether/vis-python-runtime
        {:git/url "https://github.com/Blockether/vis-python-runtime"
         :git/sha "<full release commit SHA>"}}
 :aliases {:python {:jvm-opts ["--enable-native-access=ALL-UNNAMED"]}}}
```

Run `clojure -X:deps prep` once to compile the Java bridge. Start
`clojure -M:python`. Then evaluate:

```clojure
(require '[com.blockether.vis-python-runtime :as python])

(python/use-library! "/path/to/unpacked/runtime")
(python/initialize! {:packages nil})

(try
  (python/exec! "example" "values = [1, 2, 3]")
  (python/eval-str "example" "sum(values)") ; => "6"
  (finally
    (python/close-session! "example")))
```

On Windows, use a Clojure string such as `"C:/runtime"` or
`"C:\\runtime"`. `use-library!` and Java's `Native.use` accept either the
unpacked directory or the native library file. Set the path **before the first
native call**. The interpreter keeps the loaded library for the life of the process.

## Capture printed output

An expression result and a block's printed output are different APIs. Install the
runtime in your session, then run a block:

```clojure
(python/install-runtime! "example")
(python/run-block "example" "print('hello')")
;; => JSON text containing {"stdout":"hello\n","error":null}

(python/run-block "example" "1 + 2")
;; => JSON text containing {"stdout":"","error":null}

(python/close-session! "example")
```

Java's equivalents are `Interpreter.installRuntime` and `Interpreter.runBlock`.
A block discards the value of a trailing expression. Use `print(...)` to add
text to the captured output. Parse the result with your application's JSON library.

For initialization details, callbacks, errors, and concurrency, continue with
[embedding and confinement](embedding.md).
