package com.blockether.vispython;

import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Function;
import java.util.function.Supplier;

/** Bind tool IDs and admit calls only from the active block of this session. */
final class RuntimeSessionTools {
  private final String session;
  private final Function<Map<String, Object>, Map<String, Object>> request;
  private volatile Set<String> bound = Set.of();
  private volatile String active;

  RuntimeSessionTools(String session, Function<Map<String, Object>, Map<String, Object>> request) {
    this.session = session;
    this.request = request;
  }

  Map<String, Object> bind(Map<String, Object> message) {
    if (!(message.get("add") instanceof List<?> add)
        || !(message.get("remove") instanceof List<?> remove)) {
      return failure("invalid_binding", "Supply tool rows and removal IDs.");
    }
    Set<String> next = new LinkedHashSet<>(bound);
    for (Object item : remove) {
      if (!(item instanceof String id)) {
        return failure("invalid_binding", "Supply a string for each removal ID.");
      }
      next.remove(id);
    }
    for (Object item : add) {
      if (!(item instanceof Map<?, ?> row) || !(row.get("tool") instanceof String id)
          || !(row.get("contract") instanceof Map<?, ?>)
          || !(row.get("summary") instanceof String)) {
        return failure("invalid_binding", "Supply a tool ID, contract and summary for each row.");
      }
      next.add(id);
    }
    try {
      RuntimeSessionData.apply(session, "bind_tools", List.of(add, remove));
    } catch (VisPythonException e) {
      return failure("invalid_binding", "The tool names or contracts could not be bound.");
    }
    bound = Set.copyOf(next);
    return Map.of("value", Map.of());
  }

  <T> T withBlock(String block, Supplier<T> body) {
    active = block;
    try {
      return body.get();
    } finally {
      active = null;
    }
  }

  String call(String caller, String block, String tool, String body) {
    if (!session.equals(caller) || !block.equals(active) || !bound.contains(tool)) {
      return Json.write(failure("tool_not_bound", "The tool is not bound to this block."));
    }
    Map<String, Object> payload;
    try {
      payload = Json.object(body);
    } catch (RuntimeException e) {
      return Json.write(failure("invalid_arguments", "Supply one object of named arguments."));
    }
    Map<String, Object> reply = request.apply(Map.of(
        "op", "host_call", "call", block, "service", tool, "payload", payload));
    return Json.write(reply);
  }

  static Map<String, Object> failure(String code, String message) {
    return Map.of("error", Map.of("code", code, "message", message));
  }
}
