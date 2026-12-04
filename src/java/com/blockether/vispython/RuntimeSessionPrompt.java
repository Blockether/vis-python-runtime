package com.blockether.vispython;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/** Render the package prompt from the tool IDs that the host bound. */
final class RuntimeSessionPrompt {
  private static final List<String> SHIM_NAMES = List.of("attach", "get_attachment",
      "list_attachments", "read_attachment", "show_attachment");

  private RuntimeSessionPrompt() {}

  static Map<String, Object> sections(Path root, Map<String, Object> message) {
    if (!(message.get("facts") instanceof Map<?, ?> facts)) {
      return RuntimeSessionTools.failure("invalid_facts", "Supply a prompt facts object.");
    }
    try {
      String core = Files.readString(root.resolve("core.txt"));
      String fallback = Files.readString(root.resolve("capabilities.txt"));
      if (!(facts.get("bound_tools") instanceof List<?> tools)) {
        return Map.of("value", Map.of("core", core, "capabilities", fallback.stripTrailing()));
      }
      List<String> lines = new ArrayList<>();
      lines.add(fallback.lines().findFirst().orElseThrow());
      List<String> shims = SHIM_NAMES.stream().filter(name -> tools.contains("session." + name)).toList();
      if (!shims.isEmpty()) {
        lines.add("Prebound globals (do not import): `" + String.join("`, `", shims) + "`.");
      }
      if (tools.contains("session.bash")) {
        lines.add("`subprocess`, `os.system` and `os.popen` cannot start a process here. "
            + "Use the sandbox `bash` verb.");
      } else {
        lines.add("Bash commands are off in this sandbox. `bash` is not bound, and you cannot "
            + "use a live handle. `subprocess`, `os.system` and `os.popen` raise an error. "
            + "Nothing here can start a process. Turn on 'Bash commands' in the settings dialog.");
      }
      return Map.of("value", Map.of("core", core, "capabilities", String.join("\n", lines)));
    } catch (IOException e) {
      return RuntimeSessionTools.failure("prompt_unavailable", "The runtime prompt files cannot be read.");
    }
  }
}
