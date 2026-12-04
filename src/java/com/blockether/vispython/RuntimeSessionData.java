package com.blockether.vispython;

import java.util.Map;

/** Install bounded control-frame data as guest values, never as host-supplied source. */
final class RuntimeSessionData {
  private RuntimeSessionData() {}

  static Map<String, Object> bind(String session, Map<String, Object> message) {
    if (!(message.get("slots") instanceof Map<?, ?> slots)) {
      return RuntimeSessionTools.failure("invalid_slots", "Supply an object of data slots.");
    }
    try {
      apply(session, "bind_data", slots);
      return Map.of("value", Map.of());
    } catch (VisPythonException e) {
      return RuntimeSessionTools.failure("invalid_slots", "The data slot names could not be bound.");
    }
  }

  static void apply(String session, String operation, Object data) {
    // Encode the JSON text as a string literal, so no value becomes executable code.
    String literal = Json.write(Json.write(data));
    Interpreter.exec(session, "__import__('vis_session')." + operation + "(globals(), "
        + literal + ")");
  }
}
