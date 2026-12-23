"use strict";

// The page's drawings: the score that dissolves while a job runs, and the oscilloscopes,
// pattern and score city that follow playback.
(() => {
  const COPPER = ["#ffe86e", "#ffb24a", "#ff6b6b", "#ff4fa3", "#b06bff", "#5ce1e6"];
  const DEEP = "#0f0c2b";
  const NIGHT = "#17133d";
  const INDIGO = "#342e7a";
  const STAFF = "#4e47a0";
  const PAPER = "#f4eede";
  const LIT = "#ffffff";
  const stillness = window.matchMedia("(prefers-reduced-motion: reduce)");

  // Match the canvas's pixels to its size on the page; its size in CSS pixels.
  function fit(canvas) {
    const scale = window.devicePixelRatio || 1;
    const { clientWidth: width, clientHeight: height } = canvas;
    if (canvas.width !== Math.round(width * scale)) canvas.width = Math.round(width * scale);
    if (canvas.height !== Math.round(height * scale)) canvas.height = Math.round(height * scale);
    const draw = canvas.getContext("2d");
    draw.setTransform(scale, 0, 0, scale, 0, 0);
    return { draw, width, height };
  }

  function sheet(width, height) {
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    return canvas;
  }

  // Sweeps over the job's own pages, a strip at a time, turning ink into pixels. It says that
  // work is going on, not how much is done: nothing reports that.
  function dissolve(canvas) {
    const { width, height } = canvas;
    const SPEED = 110; // pixels a second
    const STEPS = [
      { cell: 12, behind: 260 },
      { cell: 6, behind: 90 },
      { cell: 3, behind: 0 },
    ];
    const LEAD = 60;
    const screen = canvas.getContext("2d");
    let urls = [];
    let key = null;
    let run = 0;
    let frame = null;

    function pixelate(data, paperLight, cell) {
      const out = sheet(width, height);
      const draw = out.getContext("2d");
      for (let y = 0; y < height; y += cell) {
        for (let x = 0; x < width; x += cell) {
          let dark = 0;
          let count = 0;
          for (let j = y; j < Math.min(y + cell, height); j += 1) {
            for (let i = x; i < Math.min(x + cell, width); i += 1) {
              dark += Math.max(0, paperLight - data[(j * width + i) * 4]);
              count += 1;
            }
          }
          if (dark / count > 46 - cell) {
            draw.fillStyle = COPPER[Math.floor((y / height) * COPPER.length)];
            draw.fillRect(x, y, cell - 1, cell - 1);
          }
        }
      }
      return out;
    }

    // One strip of a page as ink on paper, and the same strip in each size of pixel.
    function strip(image, top, tall) {
      const page = sheet(width, height);
      const draw = page.getContext("2d", { willReadFrequently: true });
      draw.fillStyle = "#ffffff";
      draw.fillRect(0, 0, width, height);
      draw.drawImage(image, 0, -top, width, tall);
      const { data } = draw.getImageData(0, 0, width, height);
      const lights = [];
      for (let i = 0; i < data.length; i += 4 * 97) lights.push(data[i]);
      lights.sort((a, b) => a - b);
      // A photo's paper is grey, so ink is what is darker than most of the strip.
      const paperLight = lights[Math.floor(lights.length * 0.6)] - 12;
      const pixels = STEPS.map(({ cell }) => pixelate(data, paperLight, cell));
      draw.globalCompositeOperation = "multiply";
      draw.fillStyle = PAPER;
      draw.fillRect(0, 0, width, height);
      return { page, pixels, blank: !lights.some((light) => light < paperLight - 40) };
    }

    function paint({ page, pixels }, front) {
      screen.fillStyle = DEEP;
      screen.fillRect(0, 0, width, height);
      let left = 0;
      STEPS.forEach(({ cell, behind }, index) => {
        const right = Math.min(width, Math.max(0, Math.floor((front - behind) / 12) * 12));
        const edge = cell === 3 ? Math.min(width, Math.max(0, Math.floor(front))) : right;
        if (edge > left) {
          screen.drawImage(pixels[index], left, 0, edge - left, height, left, 0, edge - left, height);
          left = edge;
        }
      });
      if (left < width) {
        screen.drawImage(page, left, 0, width - left, height, left, 0, width - left, height);
      }
    }

    function sweep(drawn, mine) {
      return new Promise((resolve) => {
        const started = performance.now();
        const step = (now) => {
          if (mine !== run) return;
          const front = ((now - started) / 1000) * SPEED - LEAD;
          paint(drawn, front);
          if (front > width + LEAD * 3) resolve();
          else frame = requestAnimationFrame(step);
        };
        frame = requestAnimationFrame(step);
      });
    }

    async function perform(mine) {
      let failures = 0;
      for (let index = 0; mine === run && failures < urls.length; index += 1) {
        const image = new Image();
        image.src = urls[index % urls.length];
        try {
          await image.decode();
        } catch {
          failures += 1;
          continue;
        }
        failures = 0;
        const tall = Math.round((image.naturalHeight * width) / image.naturalWidth);
        for (let top = 0; top === 0 || top + height / 2 < tall; top += height) {
          if (mine !== run) return;
          const drawn = strip(image, top, tall);
          if (drawn.blank && urls.length > 1) continue;
          if (stillness.matches) {
            paint(drawn, width / 2);
            return;
          }
          await sweep(drawn, mine);
        }
      }
      // None of the pages would load, so let the next poll try again.
      if (mine === run) key = null;
    }

    function stop() {
      run += 1;
      cancelAnimationFrame(frame);
      key = null;
      screen.fillStyle = PAPER;
      screen.fillRect(0, 0, width, height);
    }

    // Start on these pages, or carry on if they are the ones already on show.
    function start(pages) {
      if (!pages.length || pages.join() === key) return;
      stop();
      urls = pages;
      key = pages.join();
      perform(run);
    }

    stop();
    return { start, stop };
  }

  function scopes(container) {
    let canvases = [];
    let samples = new Uint8Array(0);

    function load(music) {
      canvases = music.parts.map((name) => {
        const box = document.createElement("div");
        const label = document.createElement("span");
        label.textContent = name;
        const canvas = document.createElement("canvas");
        box.append(canvas, label);
        container.append(box);
        return canvas;
      });
    }

    function clear() {
      container.replaceChildren();
      canvases = [];
    }

    function draw(playing, analysers) {
      canvases.forEach((canvas, part) => {
        const { draw: pen, width, height } = fit(canvas);
        const analyser = playing ? analysers[part] : null;
        if (analyser) {
          if (samples.length !== analyser.fftSize) samples = new Uint8Array(analyser.fftSize);
          analyser.getByteTimeDomainData(samples);
        }
        pen.clearRect(0, 0, width, height);
        pen.fillStyle = COPPER[(part * 2 + 1) % COPPER.length];
        const middle = height / 2 + 6;
        for (let x = 0; x < width; x += 3) {
          const level = analyser ? samples[Math.floor((x / width) * samples.length)] - 128 : 0;
          const y = middle - (level / 128) * (height / 2 - 6) * 1.6;
          pen.fillRect(x, Math.round(Math.max(1, Math.min(height - 3, y)) / 3) * 3, 3, 3);
        }
      });
    }

    return { load, clear, draw };
  }

  // Only the rows in view exist: a long score has tens of thousands.
  function patternView(container) {
    const ROW_HEIGHT = 24;
    const list = container.querySelector(".rows");
    const heads = container.querySelector(".pattern-parts");
    let rows = [];
    let beat = 4;
    let ticksPerRow = 1;
    let shown = "";

    function load(music) {
      rows = window.Tracker.pattern(music);
      beat = music.rowsPerBeat;
      ticksPerRow = music.ticksPerRow;
      shown = "";
      const columns = `4rem repeat(${music.parts.length}, minmax(9.5rem, 1fr))`;
      container.style.setProperty("--columns", columns);
      heads.replaceChildren(cell("Row"), ...music.parts.map((name) => cell(name)));
    }

    function clear() {
      rows = [];
      shown = "";
      list.replaceChildren();
      heads.replaceChildren();
    }

    function cell(text, className) {
      const element = document.createElement("span");
      if (className) element.className = className;
      element.textContent = text;
      return element;
    }

    function rowElement(index, current) {
      const element = document.createElement("div");
      element.className = "row";
      const row = rows[index];
      if (!row) return element;
      element.classList.toggle("beat", index % beat === 0);
      element.classList.toggle("current", index === current);
      element.append(cell(String(index).padStart(3, "0"), "number"));
      for (const { notes, more, held } of row) {
        const box = cell(notes.length ? "" : held ? "|" : "...", notes.length ? "" : "rest");
        for (const note of notes) box.append(cell(note.name, `pitch-${note.colour}`));
        if (more) box.append(cell(`+${more}`));
        element.append(box);
      }
      return element;
    }

    function draw(ticks) {
      if (!rows.length) return;
      const current = Math.min(rows.length - 1, Math.max(0, Math.floor(ticks / ticksPerRow + 0.01)));
      const around = Math.floor(list.clientHeight / ROW_HEIGHT / 2);
      const showing = `${current}/${around}`;
      if (showing === shown) return;
      shown = showing;
      const visible = [];
      for (let index = current - around; index <= current + around; index += 1) {
        visible.push(rowElement(index, current));
      }
      list.replaceChildren(...visible);
    }

    return { load, clear, draw };
  }

  // The piece as a city: each note is a tower, low notes to the left, and playback flies along.
  function cityView(canvas) {
    const LEFT = -5;
    const STREET = 13;
    const EYE = { x: 1.5, y: 6, back: 5 };
    const BEHIND = 3;
    const AHEAD = 75;
    const BAR = 16;
    let music = null;

    const load = (next) => {
      music = next;
    };
    const clear = () => {
      music = null;
    };

    function draw(ticks, playing) {
      const { draw: pen, width, height } = fit(canvas);
      pen.fillStyle = DEEP;
      pen.fillRect(0, 0, width, height);
      if (!music) return;
      const unit = music.ticksPerQuarter / 4;
      const here = ticks / unit;
      const zoom = Math.max(width / 1000, 0.55);

      const project = (x, y, z) => {
        const scale = (520 * zoom) / (z + EYE.back);
        return [
          width / 2 + (x - EYE.x) * scale * 0.62,
          height * 0.27 + (EYE.y - y) * scale * 0.4,
        ];
      };
      const face = (corners, colour) => {
        pen.beginPath();
        for (const corner of corners) pen.lineTo(...project(...corner));
        pen.closePath();
        pen.fillStyle = colour;
        pen.fill();
      };

      for (let line = 0; line < 5; line += 1) {
        const x = LEFT + (line * STREET) / 4;
        face([[x, 0, -BEHIND], [x + 0.06, 0, -BEHIND], [x + 0.06, 0, 90], [x, 0, 90]], STAFF);
      }
      for (let bar = Math.ceil((here - BEHIND) / BAR) * BAR; bar < here + 90; bar += BAR) {
        const z = bar - here;
        const end = LEFT + STREET;
        face([[LEFT, 0, z], [end, 0, z], [end, 0, z + 0.12], [LEFT, 0, z + 0.12]], STAFF);
      }

      const lanes = Math.max(music.high - music.low + 1, 18);
      const lane = STREET / lanes;
      const spare = (lanes - (music.high - music.low + 1)) / 2;
      const wide = Math.max(lane * 0.9, 0.28);
      const towers = [];
      for (const note of music.notes) {
        const start = note.ticks / unit - here;
        const end = start + (note.durationTicks / unit) * 0.85;
        if (start > AHEAD || end < -BEHIND) continue;
        const x = LEFT + (note.midi - music.low + spare) * lane;
        towers.push({ note, x, near: Math.max(start, -BEHIND), far: end, start });
      }
      const aside = ({ x }) => Math.abs(x + wide / 2 - EYE.x);
      towers.sort((a, b) => b.near - a.near || aside(b) - aside(a));

      for (const { note, x, near, far, start } of towers) {
        const sounding = playing && start <= 0 && far > 0;
        // Long notes stay low, or they wall off the street.
        const tall = (note.durationTicks / unit > 4 ? 0.8 : 2) * (sounding ? 1.7 : 1);
        const pitch = window.Tracker.colour(note.midi, music.low, music.high);
        const colour = sounding ? LIT : COPPER[pitch];
        const right = x + wide;
        const inner = x + wide / 2 < EYE.x ? right : x;
        pen.globalAlpha = Math.max(0.12, 1 - Math.max(near, 0) / AHEAD);
        face([[inner, 0, near], [inner, tall, near], [inner, tall, far], [inner, 0, far]], INDIGO);
        face([[x, tall, near], [right, tall, near], [right, tall, far], [x, tall, far]], colour);
        face([[x, 0, near], [right, 0, near], [right, tall, near], [x, tall, near]], colour);
        if (near < 30) {
          for (let storey = 0.25; storey < tall - 0.2; storey += 0.4) {
            const [a, bottom] = project(x + wide * 0.18, storey, near);
            const [b, top] = project(right - wide * 0.18, storey + 0.13, near);
            pen.fillStyle = NIGHT;
            pen.fillRect(a, top, b - a, bottom - top);
          }
        }
      }
      pen.globalAlpha = 1;
    }

    return { load, clear, draw };
  }

  // Everything that follows playback. `draw` is called with each new position; only the view
  // on show is drawn.
  function playback(elements) {
    const views = { pattern: patternView(elements.pattern), city: cityView(elements.city) };
    const wave = scopes(elements.scopes);
    let music = null;
    let view = "pattern";
    let last = { seconds: 0, playing: false, analysers: [] };

    function draw(seconds, playing, analysers) {
      last = { seconds, playing, analysers };
      if (!music) return;
      wave.draw(playing, analysers);
      if (views[view]) views[view].draw(music.ticksAt(seconds), playing);
    }

    const redraw = () => draw(last.seconds, last.playing, last.analysers);

    function clear() {
      music = null;
      for (const part of [wave, ...Object.values(views)]) part.clear();
    }

    function load(next) {
      clear();
      music = next;
      for (const part of [wave, ...Object.values(views)]) part.load(next);
    }

    function show(name) {
      view = name;
      redraw();
    }

    window.addEventListener("resize", redraw);
    return { load, clear, draw, show };
  }

  window.Stage = { dissolve, playback };
})();
