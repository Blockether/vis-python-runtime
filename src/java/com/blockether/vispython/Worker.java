package com.blockether.vispython;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.UnixDomainSocketAddress;
import java.nio.ByteBuffer;
import java.nio.channels.Channels;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.Function;
import java.util.function.Supplier;

/**
 * The process that HOLDS an interpreter for one host session: a program of its
 * own, connected to the parent over a unix socket, serving that parent's
 * requests against the embedded CPython and asking back for its host tools.
 *
 * <p>Why a process. Confinement, the thread cap and the network capability are
 * PROCESS state - one policy for everything the interpreter serves - so a host
 * that runs many sessions gives each one a worker: its own policy, its own
 * imports, and a wedged interpreter it can kill without touching anybody
 * else's work. Why a program of its own rather than the host started twice:
 * the child then carries exactly the interpreter bridge and this loop, its
 * jail has to open nothing the host is made of, and the native image it is
 * compiled into is the runtime's, built and shipped beside the cdylib.
 *
 * <p>The wire is ONE line of JSON per message, both ways. A message carrying
 * {@code op} is a request, one without is its reply, so each side numbers its
 * own requests and no id can collide. A {@code host_cancel} event cancels an
 * outstanding host request. The parent asks {@code install_runtime},
 * {@code install_sync_tool}, {@code install_tool}, {@code install_module},
 * {@code exec}, {@code run}, {@code run_block}, {@code eval}, {@code confine},
 * {@code network}, {@code trust}, {@code stdin}, {@code interrupt},
 * {@code stack_diagnostics}, {@code dump_stacks} and {@code close}. Ordinary
 * operations take a {@code session} and optional {@code code}; stack diagnostics
 * use {@code code} only for the pre-confinement private destination path.
 * A reply carries {@code value} or {@code error}. The worker
 * asks back with {@code host} - {@code session}, {@code tool}, {@code payload}
 * - because the registry that knows what a name may call lives in the parent.
 * stdout is NOT the wire: Python that prints, or a native library writing to
 * descriptor 1, would corrupt it, so the parent gives this process's stdio a
 * log file instead.
 *
 * <p>A request runs on a thread of its own, never inline in the reader: an
 * interrupt has to reach the interpreter while a block is still running, and a
 * block that calls a host tool is itself waiting on this same socket. When the
 * parent hangs up every host call still waiting fails at once, and the process
 * leaves.
 */
public final class Worker {

  /** The executable name a platform archive ships this program under. */
  public static final String EXECUTABLE = Native.platform().startsWith("windows-")
      ? "vis-python-worker.exe" : "vis-python-worker";

  private record CallKey(String session, String id) {}

  /** The interpreter thread of each running call. */
  private static final Map<CallKey, String> CALLS = new ConcurrentHashMap<>();

  private Worker() {}

  /**
   * {@code vis-python-worker <control-socket> [--resolved-sources] [source-directory ...]},
   * {@code --runtime-session <control-socket> <scratch-dir> <runtime-dir>},
   * or {@code --version}. With {@code --resolved-sources}, the host supplies every runtime
   * source root, resolved before OS confinement; the worker never extracts bundled sources.
   */
  public static void main(String[] args) {
    if (args.length == 1 && "--version".equals(args[0])) {
      System.out.println(Native.version());
      return;
    }
    if (args.length == 0 || args[0].isBlank()) {
      System.err.println("usage: " + EXECUTABLE
          + " <control-socket> [--resolved-sources] [source-directory ...]"
          + " | --runtime-session <control-socket> <scratch-dir> <runtime-dir>");
      System.exit(2);
    }
    try {
      if ("--runtime-session".equals(args[0])) {
        if (args.length != 4) {
          throw new IllegalArgumentException(
              "--runtime-session needs a control socket, scratch directory and runtime directory");
        }
        serveSession(Path.of(args[1]), Path.of(args[2]), Path.of(args[3]));
      } else {
        serve(Path.of(args[0]), List.of(args).subList(1, args.length));
      }
      System.exit(0);
    } catch (Throwable t) {
      t.printStackTrace();
      System.exit(1);
    }
  }

  /**
   * Connect back to the parent listening on {@code socket}, start the
   * interpreter, and serve until the parent hangs up. The connection is made
   * FIRST, so a parent waiting on its accept learns at once that the process
   * came up; a start that then fails closes it, and the parent reads why in the
   * log it gave this process. Host-supplied source directories are installed at
   * interpreter initialization, before any request or host-module import is served.
   * A leading {@code --resolved-sources} marks the remaining directories as the
   * complete pre-resolved import roots, with no artifact extraction or fallback.
   */
  public static void serve(Path socket, List<String> sourcePaths) throws IOException {
    try (SocketChannel channel = SocketChannel.open(UnixDomainSocketAddress.of(socket))) {
      Peer peer = new Peer(channel);
      if (!sourcePaths.isEmpty() && "--resolved-sources".equals(sourcePaths.getFirst())) {
        if (sourcePaths.size() == 1) {
          throw new IllegalArgumentException("--resolved-sources requires runtime source directories");
        }
        Interpreter.initializeResolved(sourcePaths.subList(1, sourcePaths.size()),
            Interpreter.DEFAULT, Interpreter.DEFAULT, Interpreter.DEFAULT);
      } else {
        Interpreter.initialize(sourcePaths, Interpreter.DEFAULT, Interpreter.DEFAULT,
            Interpreter.DEFAULT);
      }
      // The caller is the interpreter's answer, forwarded whole: the parent
      // authorizes against it, and a payload naming something else is the
      // guest's word, not the interpreter's.
      Interpreter.bindHostWithCall((session, call, tool, payload) -> {
        Map<String, Object> ask = new LinkedHashMap<>();
        ask.put("op", "host");
        ask.put("session", session);
        ask.put("tool", tool);
        ask.put("payload", payload);
        if (!call.isEmpty()) {
          ask.put("call", call);
        }
        return peer.request(ask);
      });
      try {
        peer.pump();
      } finally {
        Interpreter.stackDiagnostics("");
      }
    }
  }

  private static void serveSession(Path socket, Path scratch, Path root) throws IOException {
    try (SocketChannel channel = SocketChannel.open(UnixDomainSocketAddress.of(socket))) {
      Peer peer = new Peer(channel);
      var session = new RuntimeSession(root.toAbsolutePath(), scratch.toAbsolutePath(), peer);
      peer.pumpSession(session);
    }
  }

  /** The opt-in package owns one session. */
  private static final class RuntimeSession {
    private static final String SESSION = "runtime-session";
    private final RuntimeSessionEval evaluation = new RuntimeSessionEval();
    private final Peer peer;
    private final Path root;
    private final Path scratch;
    private final RuntimeSessionTools tools;
    private boolean ready;

    RuntimeSession(Path root, Path scratch, Peer peer) {
      this.root = root;
      this.scratch = scratch;
      this.peer = peer;
      this.tools = new RuntimeSessionTools(SESSION, message -> peer.requestFrame(message, false));
    }

    private static Map<String, String> fault(String code, String message) {
      return Map.of("code", code, "message", message);
    }

    private Map<String, Object> hello(Map<String, Object> message) {
      if (ready || !Long.valueOf(1).equals(message.get("protocol_version"))
          || !"session".equals(message.get("role"))) {
        return Map.of("error", fault("invalid_hello", "Expected one hello for session protocol 1."));
      }
      Path nativeRoot = root.resolve("native");
      Path home = nativeRoot.resolve("python");
      Path sources = root.resolve("vis-python");
      if (!Files.isDirectory(home) || !Files.isRegularFile(sources.resolve("vis_runtime.py"))) {
        throw new IllegalStateException("The package is missing its interpreter or guest sources.");
      }
      Native.use(nativeRoot.resolve(Native.libraryName()).toString());
      Interpreter.initializeResolved(List.of(sources.toString()), home.toString(),
          scratch.resolve("pycache").toString(), null);
      RuntimeSessionContext.confine(root, scratch, message);
      Interpreter.installRuntime(SESSION);
      Interpreter.bindHostWithCall((session, block, tool, payload) ->
          (SESSION.equals(session) || session.isEmpty()) && RuntimeSessionEval.OUTPUT_TOOL.equals(tool)
              ? evaluation.output(block, payload) : tools.call(session, block, tool, payload));
      Interpreter.exec(SESSION, "__import__('vis_runtime')._PACKAGE_OUTPUT = True");
      Interpreter.exec(SESSION, "__import__('vis_session_sdk').install(globals(), "
          + Json.write(root.resolve("sdk").toString()) + ")");
      ready = true;
      return Map.of("value", Map.of("protocol_version", 1, "capabilities", List.of("check_source", "session_context", "session_services", "prompt_sections", "migrate_state", "chunked_session")));
    }

    void enqueueEval(ExecutorService lane, Map<String, Object> message) {
      if (!RuntimeSessionCheckpoint.hasSource(message)
          || !(message.get("block") instanceof String blockId) || blockId.isBlank()) {
        lane.execute(() -> peer.answerSession(ignored -> invalidEval(), message));
      } else if (!evaluation.enqueue(blockId)) {
        peer.answerSession(ignored -> RuntimeSessionTools.failure(
            "duplicate_block", "An eval with this block ID is already queued or active."), message);
      } else {
        lane.execute(() -> peer.answerSession(ignored -> eval(blockId, message), message));
      }
    }

    private static Map<String, Object> invalidEval() {
      return Map.of("error", fault("invalid_eval", "Send hello before eval and supply block and source."));
    }

    private Map<String, Object> eval(String blockId, Map<String, Object> message) {
      if (!ready) {
        evaluation.discard(blockId);
        return invalidEval();
      }
      final String source;
      try {
        source = RuntimeSessionCheckpoint.source(scratch, message);
      } catch (IOException | IllegalArgumentException e) {
        evaluation.discard(blockId);
        return invalidEval();
      }
      return tools.withBlock(blockId, () -> evaluation.eval(SESSION, blockId, source, peer::send));
    }

    Map<String, Object> answer(Map<String, Object> message) {
      return switch (text(message.get("op"))) {
        case "hello" -> hello(message);
        case "check_source" -> ready ? RuntimeSessionCheckpoint.check(SESSION, scratch, message) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "prompt_sections" -> ready ? RuntimeSessionPrompt.sections(root, message) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "cancel" -> evaluation.cancel(message);
        case "capture_state" -> ready ? RuntimeSessionCheckpoint.capture(SESSION, scratch) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "capture" -> ready ? RuntimeSessionState.capture(SESSION) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "restore" -> ready ? RuntimeSessionState.restore(SESSION, message) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "migrate_state", "state_chunk", "restore_state" -> ready ? RuntimeSessionMigration.answer(SESSION, scratch, message) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "bind_tools" -> ready ? tools.bind(message) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "bind_data" -> ready ? RuntimeSessionContext.bind(SESSION, message) : RuntimeSessionTools.failure("not_ready", "Send hello first.");
        case "stop" -> Map.of("value", Map.of());
        default -> Map.of("error", fault("unsupported_op", "This session operation is not supported."));
      };
    }
  }

  /** One request from the parent, answered against this process's interpreter. */
  static Object serve(Map<String, Object> message) {
    String op = String.valueOf(message.get("op"));
    String session = text(message.get("session"));
    String code = text(message.get("code"));
    String call = text(message.get("call"));
    return switch (op) {
      case "install_runtime" -> Interpreter.installRuntime(session);
      case "install_sync_tool" -> Interpreter.installSyncTool(session, code);
      case "install_tool" -> Interpreter.installTool(session, code);
      case "install_module" -> Interpreter.installModule(session, code);
      case "exec" -> runCall(session, call, () -> {
        Interpreter.exec(session, code);
        return null;
      });
      case "run" -> runCall(session, call, () -> Interpreter.run(session, code));
      case "run_block" -> runCall(session, call, () -> Interpreter.runBlock(session, code));
      case "eval" -> runCall(session, call, () -> Interpreter.eval(session, code));
      // Policy is the PROCESS's, and this process is one session's, which is
      // the whole reason the worker exists.
      case "confine" -> {
        Map<String, Object> policy = Json.object(code);
        Interpreter.confine(strings(policy.get("read")), strings(policy.get("write")),
            text(policy.get("refusal")));
        yield null;
      }
      case "network" -> {
        Map<String, Object> policy = Json.object(code);
        Interpreter.network(Boolean.TRUE.equals(policy.get("enabled")),
            text(policy.get("refusal")));
        yield null;
      }
      case "trust" -> {
        Interpreter.trust(session, "1".equals(code));
        yield null;
      }
      case "stdin" -> {
        Interpreter.stdin(code);
        yield null;
      }
      case "interrupt" -> {
        Object rawKind = message.get("kind");
        String kind = rawKind == null ? "interrupt" : text(rawKind);
        if ("cancel".equals(kind) ? call.isEmpty() : !"interrupt".equals(kind)) {
          throw new VisPythonException("interrupt needs kind interrupt, or kind cancel with a call",
              Map.of("kind", kind));
        }
        yield call.isEmpty() ? Interpreter.interrupt()
            : interruptCall(new CallKey(session, call), kind);
      }
      case "stack_diagnostics" -> Interpreter.stackDiagnostics(code);
      case "dump_stacks" -> Interpreter.dumpStacks();
      case "close" -> {
        Interpreter.trust(session, false);
        yield Interpreter.closeSession(session);
      }
      default -> throw new VisPythonException("no worker op named " + op, Map.of("op", op));
    };
  }

  /**
   * Run {@code body} as call {@code call}: its host requests carry the call id,
   * and {@code interrupt} with that id stops only this call. A request without
   * a call id runs as before.
   */
  private static String runCall(String session, String call, Supplier<String> body) {
    if (call.isEmpty()) {
      return body.get();
    }
    CallKey key = new CallKey(session, call);
    if (CALLS.putIfAbsent(key, Interpreter.thread()) != null) {
      throw new VisPythonException("call " + call + " already runs", Map.of("call", call));
    }
    try {
      return Interpreter.withCall(call, body);
    } finally {
      // Under the lock of interruptCall: the thread starts no other request
      // while an interrupt that aims at this call is still being raised.
      synchronized (CALLS) {
        CALLS.remove(key);
      }
    }
  }

  /** Interrupt only call {@code call}, answering whether a thread state took it. */
  private static boolean interruptCall(CallKey call, String kind) {
    synchronized (CALLS) {
      String ident = CALLS.get(call);
      return ident != null && Interpreter.interruptThread(ident, kind);
    }
  }

  private static String text(Object value) {
    return value == null ? "" : String.valueOf(value);
  }

  private static List<String> strings(Object value) {
    if (!(value instanceof List<?> items)) {
      return List.of();
    }
    return items.stream().map(String::valueOf).toList();
  }

  /** The parent, over one live connection: what to read, what to write, who waits. */
  private static final class Peer {
    private final BufferedReader reader;
    private final SocketChannel channel;
    private final Object writeLock = new Object();
    private final Map<Long, CompletableFuture<Map<String, Object>>> pending =
        new ConcurrentHashMap<>();
    private final AtomicLong sequence = new AtomicLong();
    private final ExecutorService requests = Executors.newCachedThreadPool(runnable -> {
      Thread thread = new Thread(runnable, "vis-python-worker");
      thread.setDaemon(true);
      return thread;
    });

    Peer(SocketChannel channel) {
      reader = new BufferedReader(
          new InputStreamReader(Channels.newInputStream(channel), StandardCharsets.UTF_8));
      this.channel = channel;
    }

    /** Write one message. A reply and a fresh request may race; a torn line is unparseable. */
    void send(Map<String, Object> message) {
      ByteBuffer bytes = StandardCharsets.UTF_8.encode(Json.write(message) + "\n");
      synchronized (writeLock) {
        try {
          while (bytes.hasRemaining()) {
            channel.write(bytes);
          }
        } catch (IOException e) {
          throw new VisPythonException("the vis process that owns this worker is gone",
              Map.of("op", text(message.get("op"))), e);
        }
      }
    }

    /** Ask the parent and answer its reply value; its error throws here. Work has no timeout. */
    String request(Map<String, Object> message) {
      Map<String, Object> reply = requestFrame(message, true);
      if (reply.containsKey("error")) {
        throw new VisPythonException(text(reply.get("error")),
            Map.of("op", text(message.get("op"))));
      }
      return text(reply.get("value"));
    }

    Map<String, Object> requestFrame(Map<String, Object> message, boolean legacy) {
      CompletableFuture<Map<String, Object>> waiting = new CompletableFuture<>();
      long id;
      synchronized (writeLock) {
        id = sequence.incrementAndGet();
        pending.put(id, waiting);
        var frame = new LinkedHashMap<>(message);
        frame.put("id", id);
        try {
          send(frame);
        } catch (RuntimeException e) {
          pending.remove(id);
          throw e;
        }
      }
      try {
        return waiting.get();
      } catch (InterruptedException cancelled) {
        if (legacy) {
          send(Map.of("event", "host_cancel", "id", id));
        }
        Thread.currentThread().interrupt();
        throw new VisPythonException("The host request was cancelled", Map.of(), cancelled);
      } catch (java.util.concurrent.ExecutionException failed) {
        throw new VisPythonException("The host request failed", Map.of(), failed.getCause());
      } finally {
        pending.remove(id);
      }
    }

    private void answer(Map<String, Object> message) {
      Map<String, Object> reply = new LinkedHashMap<>();
      reply.put("id", message.get("id"));
      try {
        reply.put("value", Worker.serve(message));
      } catch (Throwable t) {
        String reason = t.getMessage() == null || t.getMessage().isEmpty()
            ? t.toString() : t.getMessage();
        reply.put("error", reason);
      }
      send(reply);
    }

    /** The reader settles reverse calls while the session lane runs guest code. */
    void pumpSession(RuntimeSession session) throws IOException {
      ExecutorService lane = Executors.newSingleThreadExecutor(runnable -> {
        Thread thread = new Thread(runnable, "vis-runtime-session");
        thread.setDaemon(true);
        return thread;
      });
      try {
        String line;
        while ((line = reader.readLine()) != null) {
          if (line.isBlank()) {
            continue;
          }
          Map<String, Object> message = Json.object(line);
          switch (text(message.get("op"))) {
            case "" -> completeReply(message);
            case "cancel" -> answerSession(session::answer, message);
            case "eval" -> session.enqueueEval(lane, message);
            default -> lane.execute(() -> answerSession(session::answer, message));
          }
        }
      } finally {
        failPending();
        lane.shutdownNow();
        requests.shutdownNow();
      }
    }

    private void answerSession(Function<Map<String, Object>, Map<String, Object>> handle,
        Map<String, Object> message) {
      try {
        var reply = new LinkedHashMap<>(handle.apply(message));
        reply.put("id", message.get("id"));
        send(reply);
        if ("stop".equals(message.get("op"))) {
          channel.shutdownInput();
        }
      } catch (Exception e) {
        try {
          var reply = new LinkedHashMap<>(RuntimeSessionTools.failure(
              "worker_failure", "The worker could not complete the request."));
          reply.put("id", message.get("id"));
          send(reply);
        } finally {
          try {
            channel.close();
          } catch (IOException ignored) {
            // The reader is already closed.
          }
        }
      }
    }

    private void completeReply(Map<String, Object> message) {
      if (message.get("id") instanceof Number id) {
        CompletableFuture<Map<String, Object>> waiting = pending.get(id.longValue());
        if (waiting != null) {
          waiting.complete(message);
        }
      }
    }

    private void failPending() {
      var gone = new IOException("The host closed the control connection.");
      pending.values().forEach(waiting -> waiting.completeExceptionally(gone));
    }

    /**
     * Read the parent until it closes: a reply settles whoever waits for it, a
     * request goes to a thread of its own. Afterwards every pending host call
     * fails, because a guest parked on a parent that is gone would wait forever.
     */
    void pump() throws IOException {
      try {
        String line;
        while ((line = reader.readLine()) != null) {
          if (line.isBlank()) {
            continue;
          }
          Map<String, Object> message = Json.object(line);
          if (message.containsKey("op")) {
            requests.submit(() -> answer(message));
          } else {
            completeReply(message);
          }
        }
      } finally {
        failPending();
        requests.shutdownNow();
      }
    }
  }
}
