package com.blockether.vispython;

import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/** Apply host-owned grants once, and bind the session view before guest blocks. */
final class RuntimeSessionContext {
  private static final String SLOT = "session_context";

  private RuntimeSessionContext() {}

  static void confine(Path root, Path scratch, Map<String, Object> message) {
    var read = new ArrayList<>(List.of(root.toString()));
    var write = new ArrayList<>(List.of(scratch.toString()));
    if (message.get("limits") instanceof Map<?, ?> limits) {
      if (limits.get("filesystem") instanceof Map<?, ?> grants) {
        addPaths(read, grants.get("read"));
        addPaths(write, grants.get("write"));
      }
    }
    Interpreter.confine(read, write, null);
    // The audit can deny all sockets, but cannot limit them to the proxy.
    Interpreter.network(false, "This runtime package has no network access.");
  }

  private static void addPaths(List<String> into, Object value) {
    if (!(value instanceof List<?> paths)) return;
    for (Object item : paths) {
      if (!(item instanceof String path) || !Path.of(path).isAbsolute()
          || path.indexOf('\n') >= 0 || path.indexOf('\r') >= 0) {
        throw new IllegalArgumentException("Supply absolute paths for the filesystem grants.");
      }
      into.add(path);
    }
  }

  static Map<String, Object> bind(String session, Map<String, Object> message) {
    if (!(message.get("slots") instanceof Map<?, ?> slots) || !slots.containsKey(SLOT)) {
      return RuntimeSessionData.bind(session, message);
    }
    if (slots.size() != 1 || !(slots.get(SLOT) instanceof Map<?, ?> context)) {
      return RuntimeSessionTools.failure("invalid_slots", "Supply one session context slot.");
    }
    try {
      Interpreter.exec(session, "__import__('vis_session_context').bind(globals(), "
          + Json.write(Json.write(context)) + ")");
      return Map.of("value", Map.of());
    } catch (VisPythonException e) {
      return RuntimeSessionTools.failure("invalid_slots", "The session context could not be bound.");
    }
  }
}
