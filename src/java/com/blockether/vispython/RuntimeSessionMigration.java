package com.blockether.vispython;

import java.io.IOException;
import java.io.OutputStream;
import java.io.RandomAccessFile;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.DigestInputStream;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Map;

/** Transfer one sealed revision at a time without expanding the control frame limit. */
final class RuntimeSessionMigration {
  private static final long LIMIT = 256L << 20;
  private static final int CHUNK = 768 << 10;
  private static final Map<String, Object> LEGACY = Map.of(
      "runtime_id", "python", "format_id", "vis-python", "format_version", 1L);

  private RuntimeSessionMigration() {}

  static Map<String, Object> answer(String session, Path scratch, Map<String, Object> message) {
    Path in = scratch.resolve("state-transfer-in");
    Path out = scratch.resolve("state-transfer-out");
    try {
      return switch (String.valueOf(message.get("op"))) {
        case "state_chunk" -> {
          try {
            yield chunk(in, out, message);
          } catch (IOException | IllegalArgumentException e) {
            if ("write".equals(message.get("action"))) Files.deleteIfExists(in);
            throw e;
          }
        }
        case "migrate_state" -> {
          try {
            verify(in, message.get("seal"));
            yield migrate(session, in, out, message.get("from"));
          } finally {
            Files.deleteIfExists(in);
          }
        }
        case "restore_state" -> restore(session, in, out, message.get("seal"));
        default -> failure("invalid_state_transfer", "The state operation is not valid.");
      };
    } catch (IOException | IllegalArgumentException | VisPythonException e) {
      return failure("invalid_state_transfer", "The worker could not complete the state transfer.");
    }
  }

  private static Map<String, Object> chunk(Path in, Path out, Map<String, Object> message)
      throws IOException {
    if (!(message.get("offset") instanceof Long offset) || offset < 0 || offset >= LIMIT) {
      throw new IllegalArgumentException();
    }
    if ("write".equals(message.get("action")) && message.get("data") instanceof String data
        && data.length() <= CHUNK / 3 * 4) {
      byte[] raw = Base64.getDecoder().decode(data);
      if (raw.length == 0 || offset + raw.length > LIMIT) throw new IllegalArgumentException();
      if (offset == 0) {
        Files.createFile(in);
      }
      if (Files.size(in) != offset) throw new IllegalArgumentException();
      Files.write(in, raw, java.nio.file.StandardOpenOption.APPEND);
      return Map.of("value", Map.of());
    }
    if ("read".equals(message.get("action")) && message.get("size") instanceof Long size
        && size > 0 && size <= CHUNK && offset + size <= Files.size(out)) {
      byte[] raw = new byte[size.intValue()];
      try (var file = new RandomAccessFile(out.toFile(), "r")) {
        file.seek(offset);
        file.readFully(raw);
      }
      return Map.of("value", Map.of("offset", offset, "data", Base64.getEncoder().encodeToString(raw)));
    }
    throw new IllegalArgumentException();
  }

  private static Map<String, Object> migrate(String session, Path in, Path out, Object from)
      throws IOException {
    Files.deleteIfExists(out);
    if (!LEGACY.equals(from)) {
      return failure("unsupported_state_format", "The worker does not recognize this checkpoint format.");
    }
    var result = Json.object(Interpreter.run(session, "__import__('vis_state_migration').convert("
        + Json.write(in.toString()) + ", " + Json.write(out.toString()) + ")"));
    if (result.containsKey("error")) {
      return failure(String.valueOf(result.get("error")), "The worker refused an old checkpoint artifact.");
    }
    return Map.of("value", seal(out));
  }

  static void verify(Path path, Object expected) throws IOException {
    if (!seal(path).equals(expected)) throw new IllegalArgumentException();
  }

  static Map<String, Object> seal(Path path) throws IOException {
    long size = Files.size(path);
    if (size <= 0 || size > LIMIT) throw new IllegalArgumentException();
    MessageDigest digest;
    try {
      digest = MessageDigest.getInstance("SHA-256");
    } catch (NoSuchAlgorithmException e) {
      throw new IllegalStateException(e);
    }
    try (var stream = new DigestInputStream(Files.newInputStream(path), digest)) {
      stream.transferTo(OutputStream.nullOutputStream());
    }
    return Map.of("size", size, "digest", HexFormat.of().formatHex(digest.digest()));
  }

  private static Map<String, Object> restore(String session, Path in, Path out, Object expected)
      throws IOException {
    try {
      verify(in, expected);
      RuntimeSessionCheckpoint.restore(session, in);
      return Map.of("value", Map.of());
    } finally {
      Files.deleteIfExists(in);
      Files.deleteIfExists(out);
    }
  }

  private static Map<String, Object> failure(String code, String message) {
    return RuntimeSessionTools.failure(code, message);
  }
}
