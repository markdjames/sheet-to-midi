# Vendored JavaScript

Third-party files the upload page loads, copied unchanged from their npm packages so the page
works offline and fetches nothing from a CDN. Each sits in a folder named after its version;
to update one, add the new version's folder, point `index.html` at it and delete the old one.

| Folder | Package | Files taken | Licence |
| --- | --- | --- | --- |
| `opensheetmusicdisplay-2.3.1/` | [opensheetmusicdisplay](https://www.npmjs.com/package/opensheetmusicdisplay) 2.3.1 | `build/opensheetmusicdisplay.min.js`, `LICENSE` | BSD-3-Clause |
| `tonejs-midi-2.0.28/` | [@tonejs/midi](https://www.npmjs.com/package/@tonejs/midi) 2.0.28 | `build/Midi.js`, `build/Midi.js.map`, `LICENSE.md` | MIT |

The bundles include their dependencies, whose licences are kept beside them as `LICENSE.<name>`:

- OpenSheetMusicDisplay bundles VexFlow 1.2.93 (MIT), JSZip 3.10.2 (MIT, chosen from
  MIT or GPL-3.0), pako 1.0 (MIT and Zlib), loglevel (MIT) and typescript-collections (MIT).
  JSZip's own small dependencies (lie, readable-stream, setimmediate) are MIT.
- @tonejs/midi bundles midi-file 1.2.4 (MIT) and array-flatten 3.0.0 (MIT).

SHA-256 of the scripts as taken from npm:

```
caa3052d01f4e1b91fd22e12d6561269d157edced929ef88c95ecb5f9d387812  opensheetmusicdisplay-2.3.1/opensheetmusicdisplay.min.js
9165a2b3de9d378eca970b80618c3747c60ed8188b12b0f059ccf44fc6a07cc0  tonejs-midi-2.0.28/Midi.js
```

Playback needs no soundfont: `app.js` plays the notes with the Web Audio API's own oscillators.
