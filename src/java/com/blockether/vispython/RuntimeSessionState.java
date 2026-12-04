package com.blockether.vispython;

import java.util.Map;

/** Capture and restore a package checkpoint without exposing its codec on the wire. */
final class RuntimeSessionState {
  private RuntimeSessionState() {}

  static Map<String, Object> capture(String session) {
    return Map.of("value", Json.object(Interpreter.run(session,
        "__import__('vis_snapshot').capture_package(globals())")));
  }

  static Map<String, Object> restore(String session, Map<String, Object> message) {
    if (!(message.getOrDefault("source", "") instanceof String source)
        || !(message.get("values") instanceof Map<?, ?> values)) {
      return Map.of("error", Map.of("code", "invalid_restore", "message", "Supply checkpoint values."));
    }
    try {
      return Map.of("value", Json.object(Interpreter.run(session,
          "__import__('vis_snapshot').restore_package(globals(), " + Json.write(source)
              + ", __import__('json').loads(" + Json.write(Json.write(values)) + "))")));
    } catch (VisPythonException e) {
      return Map.of("error", Map.of("code", "restore_failed", "message",
          "The worker could not restore the checkpoint."));
    }
  }
}
