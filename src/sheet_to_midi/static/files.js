"use strict";

// The files chosen for one upload: their order, and what the server would refuse about them.
// Plain functions, so app.js uses them in the page and the tests run them in Node.
(() => {
  const ACCEPTED_NAME = /\.(pdf|png|jpe?g)$/i;
  const ACCEPTED_TYPE = /^(application\/pdf|image\/(png|jpeg))$/;
  const PDF_NAME = /\.pdf$/i;
  // The same words the server answers with (PDF_ALONE in input.py).
  const PDF_ALONE =
    "A PDF has to be uploaded on its own. To send the pages of a score as separate files, " +
    "use PNG or JPEG images.";
  const NOT_ACCEPTED = "This file isn't a PDF, PNG or JPEG. Upload one of those.";

  // Names compared as people read them: "page 2" before "page 10", and case ignored.
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

  function byName(files) {
    return [...files].sort((a, b) => collator.compare(a.name, b.name));
  }

  function isPdf(file) {
    return file.type === "application/pdf" || PDF_NAME.test(file.name);
  }

  function isAccepted(file) {
    return ACCEPTED_NAME.test(file.name) || ACCEPTED_TYPE.test(file.type);
  }

  // What the server would refuse about these files, in its words, or null if nothing.
  function problem(files, limits) {
    const { maxBytes, maxMb, maxPages } = limits;
    const several = files.length > 1;
    for (const [index, file] of files.entries()) {
      if (!isAccepted(file)) {
        return several ? `File ${index + 1} of ${files.length}: ${NOT_ACCEPTED}` : NOT_ACCEPTED;
      }
    }
    if (several && files.some(isPdf)) return PDF_ALONE;
    if (several && maxPages && files.length > maxPages) {
      return `That's ${files.length} files; the limit is ${maxPages} pages.`;
    }
    const total = files.reduce((sum, file) => sum + file.size, 0);
    if (maxBytes && total > maxBytes) {
      return `${several ? "These files are" : "This file is"} too large; the limit is ${maxMb} MB.`;
    }
    return null;
  }

  // The list with the item at `index` moved by `step` places, or as it was at either end.
  function move(files, index, step) {
    const target = index + step;
    if (index < 0 || index >= files.length || target < 0 || target >= files.length) {
      return [...files];
    }
    const moved = [...files];
    [moved[index], moved[target]] = [moved[target], moved[index]];
    return moved;
  }

  const api = { byName, isPdf, problem, move, PDF_ALONE };
  if (typeof module === "object" && module.exports) module.exports = api;
  else globalThis.SheetFiles = api;
})();
