package com.blockether.vispython;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;
import java.util.zip.ZipFile;

/** Move source and checkpoint bytes outside the JSON frame. */
final class RuntimeSessionCheckpoint {
  private static final long SOURCE_BYTES = 4L << 20;

  private RuntimeSessionCheckpoint() {}

  static Map<String, Object> capture(String session, Path scratch) {
    Path output = scratch.resolve("state-transfer-out");
    try {
      Files.deleteIfExists(output);
      Interpreter.exec(session, "__import__('vis_session_checkpoint').capture(globals(), "
          + Json.write(output.toString()) + ")");
      return Map.of("value", RuntimeSessionMigration.seal(output));
    } catch (IOException | IllegalArgumentException | VisPythonException e) {
      return RuntimeSessionTools.failure("capture_failed", "The worker could not capture the checkpoint.");
    }
  }

  static void restore(String session, Path input) throws IOException {
    String codec;
    try (var zip = new ZipFile(input.toFile())) {
      codec = zip.getEntry("manifest.json") == null ? "vis_state_migration" : "vis_session_checkpoint";
    }
    Interpreter.run(session, "__import__('" + codec + "').restore(globals(), "
        + Json.write(input.toString()) + ")");
  }

  static boolean hasSource(Map<String, Object> message) {
    return (message.get("source") instanceof String && !message.containsKey("source_ref"))
        || (message.get("source_ref") instanceof Map<?, ?> && !message.containsKey("source"));
  }

  static String source(Path scratch, Map<String, Object> message) throws IOException {
    if (!hasSource(message)) throw new IllegalArgumentException();
    if (message.get("source") instanceof String inline) return inline;
    Path input = scratch.resolve("state-transfer-in");
    try {
      if (Files.size(input) > SOURCE_BYTES) throw new IllegalArgumentException();
      RuntimeSessionMigration.verify(input, message.get("source_ref"));
      return Files.readString(input, StandardCharsets.UTF_8);
    } finally {
      Files.deleteIfExists(input);
    }
  }

  static Map<String, Object> check(String session, Path scratch, Map<String, Object> message) {
    try {
      String text = source(scratch, message);
      if (!message.containsKey("source_ref")) {
        return RuntimeSessionSource.check(session, Map.of("source", text));
      }
      var result = Json.object(Interpreter.run(session,
          "__import__('vis_session_source').check(globals(), " + Json.write(text) + ", " + SOURCE_BYTES + ")"));
      if (!(result.get("source") instanceof String replacement)) return Map.of("value", result);
      Path output = scratch.resolve("state-transfer-out");
      Files.deleteIfExists(output);
      Files.writeString(output, replacement, StandardCharsets.UTF_8);
      return Map.of("value", Map.of("problems", result.get("problems"),
          "source_ref", RuntimeSessionMigration.seal(output)));
    } catch (IOException | IllegalArgumentException e) {
      return RuntimeSessionTools.failure("invalid_source", "The worker could not verify the source transfer.");
    }
  }
}
