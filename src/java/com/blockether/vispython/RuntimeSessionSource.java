package com.blockether.vispython;

import java.util.Map;

/** Ask the package to check a block without executing it. */
final class RuntimeSessionSource {
  private RuntimeSessionSource() {}

  static Map<String, Object> check(String session, Map<String, Object> message) {
    if (!(message.get("source") instanceof String source)) {
      return RuntimeSessionTools.failure("invalid_source", "Supply source text.");
    }
    String literal = Json.write(source);
    return Map.of("value", Json.object(Interpreter.run(session,
        "__import__('vis_session_source').check(globals(), " + literal + ")")));
  }
}
