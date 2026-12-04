package com.blockether.vispython;

import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Consumer;

/** Own the active block, its bounded output stream, and its interrupt target. */
final class RuntimeSessionEval {
  static final String OUTPUT_TOOL = "__vis_package_output__";
  private static final int OUTPUT_BYTES = 64 * 1024;
  private static final int OUTPUT_FRAMES = 1024;
  private final Object lifecycle = new Object();
  private volatile Block active;
  private final Map<String, Boolean> queued = new HashMap<>();

  boolean enqueue(String id) {
    synchronized (lifecycle) {
      return (active == null || !active.id.equals(id)) && queued.putIfAbsent(id, false) == null;
    }
  }

  void discard(String id) {
    synchronized (lifecycle) {
      queued.remove(id);
    }
  }

  private static final class Block {
    final String id;
    final String thread = Interpreter.thread();
    final Consumer<Map<String, Object>> send;
    int bytes = OUTPUT_BYTES;
    int frames = OUTPUT_FRAMES;
    boolean truncated;
    boolean closed;
    volatile boolean cancelled;

    Block(String id, Consumer<Map<String, Object>> send) {
      this.id = id;
      this.send = send;
    }

    synchronized boolean output(String stream, String text) {
      if (closed) return false;
      int size = text.getBytes(StandardCharsets.UTF_8).length;
      if (frames == 0 || size > bytes) {
        truncated = true;
        return false;
      }
      bytes -= size;
      frames--;
      send.accept(Map.of("event", "output", "block", id, "stream", stream, "data", text));
      return true;
    }

    synchronized boolean close() {
      closed = true;
      return truncated;
    }
  }

  Map<String, Object> eval(String session, String id, String source,
      Consumer<Map<String, Object>> send) {
    Block block = new Block(id, send);
    synchronized (lifecycle) {
      if (Boolean.TRUE.equals(queued.remove(id))) return cancelled();
      active = block;
    }
    String error;
    Object value = null;
    boolean truncated;
    try {
      Map<String, Object> result = Json.object(
          Interpreter.withCall(id, () -> Interpreter.runBlock(session, source)));
      error = result.get("error") instanceof String text ? text : "";
      value = result.get("value");
    } catch (VisPythonException e) {
      if (!block.cancelled) throw e;
      error = "";
    } finally {
      synchronized (lifecycle) {
        active = null;
      }
      truncated = block.close();
    }
    if (block.cancelled) return cancelled();
    if (truncated) return result("output_limit", "The block output exceeded the limit.");
    if (!error.isBlank()) {
      int end = error.offsetByCodePoints(0, Math.min(4096, error.codePointCount(0, error.length())));
      return result("guest_error", error.substring(0, end));
    }
    var result = new LinkedHashMap<String, Object>(Map.of("stdout", "", "settled", true));
    if (value != null) result.put("value", value);
    return Map.of("value", result);
  }

  Map<String, Object> cancel(Map<String, Object> message) {
    if (!(message.get("call") instanceof String id)) return Map.of("value", Map.of());
    // The control reader may receive cancel before the serial executor starts eval.
    // If eval has started but is not in the native call yet, retry briefly.
    for (int attempt = 0; attempt < 20; attempt++) {
      synchronized (lifecycle) {
        Block block = active;
        if (block == null || !block.id.equals(id)) {
          if (attempt == 0) queued.replace(id, true);
          break;
        }
        block.cancelled = true;
        if (Interpreter.interruptThread(block.thread, "cancel")) break;
      }
      try {
        Thread.sleep(2);
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
        break;
      }
    }
    return Map.of("value", Map.of());
  }

  String output(String id, String payload) {
    Block block = active;
    if (block == null) return "null";
    if (payload.isEmpty()) return block.id.equals(id) ? Json.write(id) : "null";
    // Guest threads share the stream's block ID but do not inherit native call scope.
    if (!id.isEmpty() && !block.id.equals(id)) return "null";
    if (payload.length() > 100_000) return "false";
    if (Json.parse(payload) instanceof List<?> parts && parts.size() == 3
        && block.id.equals(parts.get(0)) && parts.get(1) instanceof String stream
        && parts.get(2) instanceof String text && ("stdout".equals(stream) || "stderr".equals(stream))) {
      return Boolean.toString(block.output(stream, text));
    }
    return "false";
  }

  private static Map<String, Object> cancelled() {
    return result("cancelled", "The block was cancelled.");
  }

  private static Map<String, Object> result(String code, String message) {
    return Map.of("value", Map.of("stdout", "", "settled", true,
        "error", Map.of("code", code, "message", message)));
  }
}
