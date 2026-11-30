package com.blockether.vispython;

import java.io.InputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileAlreadyExistsException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * The Python this runtime executes, found wherever the artifact happens to be.
 *
 * <p>The cdylib is resolved at runtime and so are the sources: a consumer that
 * took this library as a jar has no {@code resources/} directory to point at,
 * and a native image has no directory at all. The jar therefore carries a
 * {@code vis-python-runtime/SOURCES} manifest naming every file it ships, and
 * this class turns that manifest into DIRECTORIES CPython can import from -
 * because {@code sys.path} takes paths, not classpath entries.
 *
 * <p>Two shapes, one rule: when a listed resource already IS a file on disk -
 * a checkout, a {@code :local/root} dependency, an exploded classpath - its own
 * directory is used and nothing is copied. Otherwise every listed file is
 * extracted once per source digest under {@code ~/.vis/python/sources}. A marker
 * file makes repeated starts reuse the same tree without rewriting it.
 *
 * <p>A native image must be told to embed these resources; the manifest is the
 * list to register, and it is the reason the list exists as data rather than as
 * a directory walk, which no image can perform.
 */
public final class Sources {

  /** Classpath resource naming every Python file the artifact ships. */
  public static final String MANIFEST = "vis-python-runtime/SOURCES";

  private static final Pattern DIGEST = Pattern.compile("sha256 ([^/ ]+) ([0-9a-f]{64})");

  private record Manifest(Map<String, List<String>> entries, Map<String, String> digests) {}

  private Sources() {}

  /** Every directory this artifact provides, empty when it ships none. */
  public static List<String> roots() {
    return roots(Sources.class.getClassLoader(), cache());
  }

  /** Where extraction lands: {@code ~/.vis/python/sources/<version>}. */
  public static Path cache() {
    String dir = Locations.sourcesDir();
    return dir == null ? null : Path.of(dir, Native.version());
  }

  /** The same, for a host that resolves the library through a classloader of its own. */
  public static List<String> roots(ClassLoader loader, Path cache) {
    URL anchor = loader.getResource(MANIFEST);
    if (anchor == null) {
      return List.of();
    }
    Manifest manifest = manifest(anchor);
    List<String> roots = new ArrayList<>();
    for (Map.Entry<String, List<String>> entry : manifest.entries().entrySet()) {
      String root = entry.getKey();
      String onDisk = directory(anchor, root, entry.getValue().get(0));
      roots.add(onDisk != null ? onDisk
          : extract(anchor, cache, root, entry.getValue(), manifest.digests().get(root)));
    }
    return List.copyOf(roots);
  }

  /**
   * A file this artifact ships, addressed from the MANIFEST's own URL rather
   * than looked up by name.
   *
   * <p>The lookup is what cannot be used: an embedding host with a directory of
   * the same name earlier on the classpath answers first, and the runtime then
   * imports the host's files while believing they are its own. The manifest is
   * unique to this library, so everything beside it is addressed relative to it
   * - which works the same for a directory, a jar and an image resource.
   */
  private static URL beside(URL anchor, String entry) {
    String text = anchor.toString();
    int at = text.lastIndexOf(MANIFEST);
    if (at < 0) {
      return null;
    }
    try {
      return java.net.URI.create(text.substring(0, at) + entry).toURL();
    } catch (Exception e) {
      return null;
    }
  }



  /** The manifest's entries grouped by their first path segment, order kept. */
  private static Manifest manifest(URL anchor) {
    Map<String, List<String>> grouped = new LinkedHashMap<>();
    Map<String, String> digests = new LinkedHashMap<>();
    try (InputStream in = anchor.openStream()) {
      String text = new String(in.readAllBytes(), StandardCharsets.UTF_8);
      for (String line : text.split("\n")) {
        String entry = line.trim();
        var digest = DIGEST.matcher(entry);
        if (digest.matches()) {
          digests.put(digest.group(1), digest.group(2));
          continue;
        }
        int slash = entry.indexOf('/');
        if (entry.isEmpty() || slash <= 0) {
          continue;
        }
        grouped.computeIfAbsent(entry.substring(0, slash), root -> new ArrayList<>()).add(entry);
      }
    } catch (Exception e) {
      throw new VisPythonException("vis-python: the source manifest could not be read",
          Map.of("resource", MANIFEST), e);
    }
    return new Manifest(grouped, digests);
  }

  /**
   * The directory holding {@code entry} when the resource is a plain file, else
   * null - which is every packaged shape, jar and image alike.
   */
  private static String directory(URL anchor, String root, String entry) {
    URL url = beside(anchor, entry);
    if (url == null || !"file".equals(url.getProtocol())) {
      return null;
    }
    try {
      Path file = Path.of(url.toURI());
      Path directory = file;
      // The entry is relative to the classpath root, so climbing one parent per
      // segment lands on the classpath entry; the root's own directory is one
      // below that.
      for (int i = entry.split("/").length - 1; i > 1; i--) {
        directory = directory.getParent();
      }
      directory = directory.getParent();
      return Files.isDirectory(directory) && directory.endsWith(root)
          ? directory.toAbsolutePath().toString()
          : null;
    } catch (Exception e) {
      return null;
    }
  }

  /** Copy one root's files out of the artifact, once per source digest. */
  private static String extract(URL anchor, Path cache, String root, List<String> entries,
      String packagedDigest) {
    if (cache == null) {
      throw new VisPythonException("vis-python: no home directory to extract Python sources into",
          Map.of("root", root));
    }
    Path directory = cache.resolve(root);
    try {
      if (packagedDigest != null) {
        Path revision = cache.resolve(packagedDigest);
        if (Files.isRegularFile(revision.resolve(root + ".complete"))) {
          return revision.resolve(root).toAbsolutePath().toString();
        }
      }
      // Guest source can change without changing the native ABI version. Never reuse
      // an older artifact's sources or overwrite a tree another process is using.
      MessageDigest digest = MessageDigest.getInstance("SHA-256");
      Map<String, byte[]> sources = new LinkedHashMap<>();
      for (String entry : entries) {
        URL source = beside(anchor, entry);
        try (InputStream in = source == null ? null : source.openStream()) {
          if (in == null) {
            throw new VisPythonException("vis-python: the artifact does not carry a listed source",
                Map.of("resource", entry, "resource-manifest", MANIFEST));
          }
          byte[] body = in.readAllBytes();
          sources.put(entry, body);
          digest.update(entry.getBytes(StandardCharsets.UTF_8));
          digest.update((byte) 0);
          digest.update(body);
          digest.update((byte) 0);
        }
      }
      String actualDigest = HexFormat.of().formatHex(digest.digest());
      if (packagedDigest != null && !packagedDigest.equals(actualDigest)) {
        throw new VisPythonException("vis-python: packaged source digest does not match",
            Map.of("root", root, "resource-manifest", MANIFEST));
      }
      Path revision = cache.resolve(actualDigest);
      directory = revision.resolve(root);
      Path marker = revision.resolve(root + ".complete");
      if (Files.isRegularFile(marker)) {
        return directory.toAbsolutePath().toString();
      }
      for (Map.Entry<String, byte[]> source : sources.entrySet()) {
        Path out = revision.resolve(source.getKey());
        Files.createDirectories(out.getParent());
        // Another process can finish the same revision while we are still copying.
        // Never truncate a file that it may already be importing.
        Path draft = Files.createTempFile(out.getParent(), ".source-", ".tmp");
        try {
          Files.write(draft, source.getValue());
          Files.move(draft, out, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
        } finally {
          Files.deleteIfExists(draft);
        }
      }
      // Written last: a start interrupted halfway must extract again rather
      // than import a tree missing whatever had not been copied yet.
      try {
        Files.createFile(marker);
      } catch (FileAlreadyExistsException e) {
        // Another process has published the same complete revision.
      }
    } catch (VisPythonException e) {
      throw e;
    } catch (Exception e) {
      throw new VisPythonException("vis-python: the Python sources could not be extracted",
          Map.of("root", root, "path", directory.toString()), e);
    }
    return directory.toAbsolutePath().toString();
  }
}
