// A left-to-right match is safe only if different URL occurrences cannot
// share characters. Include partial suffixes and overlaps with the same URL.
function canOverlap(urls) {
  const starts = new Set(urls.map((url) => url[0]));
  for (const url of urls) {
    for (let i = 0; i < url.length; i++) {
      if (!starts.has(url[i])) continue;
      const suffix = url.slice(i);
      for (const other of urls) {
        if (i === 0 && url === other) continue;
        if (suffix.startsWith(other) || other.startsWith(suffix)) return true;
      }
    }
  }
  return false;
}

function compileRestore(paths) {
  const urls = [...paths.keys()].sort((a, b) => b.length - a.length);
  function restoreInOrder(markdown) {
    for (const url of urls) {
      if (markdown.includes(url)) markdown = markdown.split(url).join(paths.get(url));
    }
    return markdown;
  }

  if (urls.length < 2) return restoreInOrder;
  const escaped = urls.map((url) => url.replace(/[.*+?^$()|[\]{}\\]/g, "\\$&"));
  const source = escaped.join("|");
  // Bound both the work of checking overlaps and the compiled expression.
  if (source.length > 64 * 1024 || canOverlap(urls)) return restoreInOrder;
  const pattern = new RegExp(source, "g");
  return (markdown) => {
    let matched = false;
    const raw = markdown.replace(pattern, (url) => {
      matched = true;
      return paths.get(url);
    });
    // A path can introduce another URL, even across a replacement boundary.
    // Disjoint matches guarantee that such a URL survives the parallel pass.
    if (matched && raw.search(pattern) !== -1) return restoreInOrder(markdown);
    return raw;
  };
}

export function createPreviewPaths() {
  const paths = new Map();
  let restore;
  return {
    set(url, path) {
      if (!url || paths.get(url) === path) return;
      if (!paths.has(url)) restore = null;
      paths.set(url, path);
    },
    restore(markdown) {
      restore ??= compileRestore(paths);
      return restore(markdown);
    },
  };
}
