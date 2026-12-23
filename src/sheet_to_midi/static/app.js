"use strict";

(() => {
  const POLL_MS = 2000;
  const MAX_POLL_FAILURES = 5;
  const STAGES = {
    queued: "Waiting for its turn…",
    rendering: "Reading pages…",
    recognising: "Recognising music… this can take a minute",
    converting: "Making MIDI…",
  };
  const NETWORK_ERROR = "Couldn't reach the server. Check your connection and try again.";
  const VENDOR = {
    osmd: "/static/vendor/opensheetmusicdisplay-2.3.1/opensheetmusicdisplay.min.js",
    midi: "/static/vendor/tonejs-midi-2.0.28/Midi.js",
  };
  const NO_PREVIEW = "Couldn't draw a preview of this score. You can still download it.";
  const NO_PLAYBACK = "Couldn't load the MIDI for playback. You can still download it.";
  const NO_AUDIO = "This browser can't play audio.";
  const TEMPO_MIN = 20;
  const TEMPO_MAX = 300;

  const $ = (id) => document.getElementById(id);
  const body = document.body;
  const maxBytes = Number(body.dataset.maxUploadBytes) || 0;
  const maxMb = body.dataset.maxUploadMb;
  const maxPages = Number(body.dataset.maxPages) || 0;
  const limits = { maxBytes, maxMb, maxPages };
  const Files = window.SheetFiles;
  const sections = { choose: $("choose"), progress: $("progress"), done: $("done"), failed: $("failed") };
  const views = ["pattern", "city", "score", "original"];
  const dissolve = window.Stage.dissolve($("dissolve"));
  const playback = window.Stage.playback({
    pattern: $("pattern"),
    city: $("city"),
    scopes: $("scopes"),
  });
  const input = $("file");
  const drop = $("drop");

  let timer = null;
  let current = null; // the ID of the finished job on show
  let pollFailures = 0;
  let lastAnnounced = "";
  // Bumped whenever the page starts over, so a late reply for an old job is ignored.
  let generation = 0;
  // The files chosen for the next upload, in page order.
  let chosen = [];
  // Whether the person has moved a file, so a later pick mustn't re-sort the list.
  let reordered = false;

  function show(name, focus) {
    for (const [key, section] of Object.entries(sections)) section.hidden = key !== name;
    if (name !== "progress") dissolve.stop();
    if (focus) {
      const heading = sections[name].querySelector("h2");
      if (heading) heading.focus();
    }
  }

  function announce(text) {
    if (text === lastAnnounced) return;
    lastAnnounced = text;
    $("status").textContent = text;
  }

  function stopPolling() {
    clearTimeout(timer);
    timer = null;
  }

  function jobFromHash() {
    const match = /^#job=([A-Za-z0-9_-]+)$/.exec(location.hash);
    return match ? match[1] : null;
  }

  function setHash(jobId) {
    const url = jobId ? `#job=${jobId}` : location.pathname + location.search;
    history.replaceState(null, "", url);
  }

  async function errorMessage(response) {
    try {
      const data = await response.json();
      if (typeof data.detail === "string") return data.detail;
    } catch {
      // Not JSON: fall through to a message from the status code.
    }
    if (response.status === 413) return `This file is too large; the limit is ${maxMb} MB.`;
    return `Something went wrong (error ${response.status}). Please try again.`;
  }

  function fail(message) {
    stopPolling();
    $("error").textContent = message;
    // A job that failed still has its upload on the server; anything else has nothing there.
    $("delete-failed").hidden = !current;
    $("delete-failed-message").textContent = "";
    show("failed", true);
    announce(message);
  }

  function notice(text) {
    $("notice").textContent = text;
    $("notice").hidden = !text;
  }

  // Start over. `keepChosen` keeps the chosen files, after an upload the server refused.
  function reset(keepChosen = false) {
    generation += 1;
    current = null;
    stopPolling();
    player.clear();
    preview.clear();
    midiOptions.clear();
    setHash(null);
    input.value = "";
    if (!keepChosen) {
      chosen = [];
      reordered = false;
      $("pages-choice").value = "";
    }
    renderChosen();
    lastAnnounced = "";
    $("status").textContent = "";
    $("delete-message").textContent = "";
    $("delete-failed-message").textContent = "";
    notice("");
    show("choose");
    if (keepChosen && chosen.length) $("chosen-heading").focus();
    else input.focus();
  }

  // Mark the steps before `stage` as done and its own as under way.
  function showSteps(stage) {
    const steps = [...$("steps").children];
    const now = steps.findIndex((step) => step.dataset.stage === stage);
    steps.forEach((step, index) => {
      step.dataset.state = index < now ? "done" : index === now ? "now" : "next";
    });
  }

  function showProgress(stage, job) {
    const { pages } = job;
    show("progress", sections.progress.hidden);
    const text = STAGES[stage] || STAGES.queued;
    $("stage").textContent = text;
    showSteps(stage);
    dissolve.start(recognisedPages(job).map((page) => pageUrl(job.id, page)));
    $("pages").textContent = pages ? `${pages} ${pages === 1 ? "page" : "pages"}` : "";
    announce(text);
  }

  function showDone(job) {
    current = job.id;
    $("delete-message").textContent = "";
    $("save-message").textContent = "";
    $("download-midi").href = job.downloads.midi;
    $("download-musicxml").href = job.downloads.musicxml;
    midiOptions.load(job, generation);
    // Focus moves to the "Your music is ready" heading, which is read out; don't say it twice.
    lastAnnounced = "";
    $("status").textContent = "";
    show("done", true);
    preview.load(job, generation);
    player.load(job.downloads.midi, generation);
  }

  // Each vendored script is loaded once, when a finished job first needs it.
  const scripts = new Map();
  function loadScript(src) {
    if (!scripts.has(src)) {
      scripts.set(
        src,
        new Promise((resolve, reject) => {
          const script = document.createElement("script");
          script.src = src;
          script.onload = resolve;
          script.onerror = () => {
            scripts.delete(src);
            script.remove();
            reject(new Error(`Couldn't load ${src}`));
          };
          document.head.append(script);
        }),
      );
    }
    return scripts.get(src);
  }

  const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

  const pageUrl = (jobId, page) => `/api/jobs/${encodeURIComponent(jobId)}/pages/${page}.png`;

  // The pages that were recognised: the ones chosen, or every page.
  function recognisedPages(job) {
    if (Array.isArray(job.selected_pages)) return job.selected_pages;
    return Array.from({ length: job.pages || 0 }, (_, index) => index + 1);
  }

  // A sentence describing the score, from the MusicXML itself: it is the preview's text
  // alternative, and still says something when the drawing fails.
  function describeScore(xml, pages) {
    const doc = new DOMParser().parseFromString(xml, "application/xml");
    if (doc.querySelector("parsererror")) return null;
    const parts = doc.querySelectorAll("part-list > score-part").length;
    const first = doc.querySelector("score-partwise > part");
    const bars = first ? first.querySelectorAll(":scope > measure").length : 0;
    const notes = [...doc.querySelectorAll("note")].filter((note) => !note.querySelector("rest")).length;
    const counts = [plural(parts, "part"), plural(bars, "bar"), plural(notes, "note")];
    if (pages) counts.unshift(plural(pages, "page"));
    return `Recognised score: ${counts.join(", ")}.`;
  }

  const preview = (() => {
    const score = $("score");
    const original = $("original");
    const summary = $("score-summary");
    let osmd = null; // the drawing that finished loading for the current job
    let drawing = null; // the latest drawing made, finished or not

    // An OpenSheetMusicDisplay with autoResize keeps a window resize listener that redraws it
    // into the container, so one that's no longer wanted has to let go of it.
    function dispose(instance) {
      if (!instance) return;
      try {
        instance.AutoResizeEnabled = false;
        instance.clear();
      } catch {
        // Nothing drawn yet.
      }
    }

    function view(name) {
      for (const each of views) {
        $(`show-${each}`).setAttribute("aria-pressed", String(each === name));
        $(each).hidden = each !== name;
      }
      // The score is drawn to its container's width, which is zero while it is hidden.
      if (name === "score" && osmd) osmd.render();
      playback.show(name);
    }
    for (const each of views) $(`show-${each}`).addEventListener("click", () => view(each));

    // The pattern and the city are drawn from the MIDI's notes; without any, show the score.
    function hasNotes(any) {
      $("show-pattern").disabled = !any;
      $("show-city").disabled = !any;
      if (!any && $("score").hidden && original.hidden) view("score");
    }

    function clear() {
      dispose(drawing);
      drawing = null;
      score.replaceChildren();
      original.replaceChildren();
      summary.textContent = "";
      osmd = null;
      hasNotes(true);
      view("pattern");
    }

    async function load(job, run) {
      clear();
      const pages = recognisedPages(job);
      for (const page of pages) {
        const image = document.createElement("img");
        image.src = pageUrl(job.id, page);
        image.alt = `Page ${page} of ${job.pages} of your upload`;
        image.loading = "lazy";
        original.append(image);
      }
      summary.textContent = "Drawing the score…";
      let xml;
      try {
        const response = await fetch(job.downloads.musicxml, { cache: "no-store" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        xml = await response.text();
        if (run !== generation) return;
        summary.textContent = describeScore(xml, pages.length) || NO_PREVIEW;
        await loadScript(VENDOR.osmd);
        if (run !== generation) return;
        const instance = new window.opensheetmusicdisplay.OpenSheetMusicDisplay(score, {
          autoResize: true,
          backend: "svg",
          drawTitle: false,
          drawingParameters: "compacttight",
        });
        drawing = instance;
        await instance.load(xml);
        if (run !== generation) {
          if (drawing !== instance) dispose(instance);
          return;
        }
        osmd = instance;
        if (!score.hidden) osmd.render();
      } catch {
        if (run !== generation) return;
        dispose(drawing);
        drawing = null;
        score.replaceChildren();
        const described = xml ? describeScore(xml, pages.length) : null;
        summary.textContent = described ? `${NO_PREVIEW} ${described}` : NO_PREVIEW;
      }
    }

    return { load, clear, hasNotes };
  })();

  // Plays MIDI with the Web Audio API's oscillators, so no soundfont has to be downloaded.
  const player = (() => {
    const LOOKAHEAD_S = 0.5;
    // Timers in a background tab run about once a second, so look further ahead there.
    const HIDDEN_LOOKAHEAD_S = 2;
    const TICK_MS = 100;
    const START_DELAY_S = 0.05;
    const playButton = $("play");
    const stopButton = $("stop");
    const position = $("position");
    const time = $("time");
    const message = $("player-message");

    let context = null;
    let master = null;
    let buses = []; // an analyser for each part, which its oscilloscope reads
    let notes = [];
    let duration = 0;
    let offset = 0; // seconds into the piece when playback (re)started, or where it's paused
    let startedAt = 0; // context.currentTime matching `offset`
    let next = 0; // index of the next note to schedule
    let playing = false;
    let ticker = null;
    let frame = null;
    let voices = new Set();
    let starting = false; // waiting for the audio context to resume
    let session = 0; // bumped by stop and clear, so a start they overtake gives up
    let loading = 0; // bumped per load, so only the latest load's MIDI is kept

    const clock = (seconds) => {
      const whole = Math.max(0, Math.floor(seconds));
      return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
    };

    function now() {
      return playing ? offset + (context.currentTime - startedAt) : offset;
    }

    function showPosition(seconds) {
      position.value = String(seconds);
      const text = `${clock(seconds)} of ${clock(duration)}`;
      position.setAttribute("aria-valuetext", text);
      time.textContent = `${clock(seconds)} / ${clock(duration)}`;
      playback.draw(seconds, playing, buses);
    }

    function silence() {
      for (const voice of voices) {
        try {
          voice.stop();
        } catch {
          // Already stopped.
        }
      }
      voices = new Set();
    }

    function bus(part) {
      if (!buses[part]) {
        buses[part] = context.createAnalyser();
        buses[part].fftSize = 1024;
        buses[part].connect(master);
      }
      return buses[part];
    }

    function voice(note, when) {
      const frequency = 440 * 2 ** ((note.midi - 69) / 12);
      const osc = context.createOscillator();
      const gain = context.createGain();
      osc.type = "triangle";
      osc.frequency.value = frequency;
      const level = 0.15 + 0.35 * (note.velocity || 0.8);
      const end = when + Math.max(note.duration, 0.05);
      gain.gain.setValueAtTime(0, when);
      gain.gain.linearRampToValueAtTime(level, when + 0.01);
      gain.gain.setTargetAtTime(level * 0.6, when + 0.01, 0.2);
      gain.gain.setTargetAtTime(0, end, 0.03);
      osc.connect(gain).connect(bus(note.part));
      osc.start(when);
      osc.stop(end + 0.2);
      voices.add(osc);
      osc.onended = () => voices.delete(osc);
    }

    function schedule() {
      const horizon = now() + (document.hidden ? HIDDEN_LOOKAHEAD_S : LOOKAHEAD_S);
      while (next < notes.length && notes[next].time < horizon) {
        const note = notes[next];
        next += 1;
        if (note.time + note.duration <= offset) continue;
        const when = startedAt + Math.max(0, note.time - offset);
        voice({ ...note, duration: note.time + note.duration - Math.max(note.time, offset) }, when);
      }
      if (now() >= duration) finish();
    }

    function animate() {
      showPosition(Math.min(now(), duration));
      frame = requestAnimationFrame(animate);
    }

    function setPlaying(value) {
      playing = value;
      playButton.textContent = value ? "Pause" : "Play";
    }

    function halt() {
      clearInterval(ticker);
      cancelAnimationFrame(frame);
      ticker = null;
      frame = null;
      silence();
    }

    async function play() {
      if (playing || starting) return;
      if (!context) {
        const Context = window.AudioContext || window.webkitAudioContext;
        if (!Context) {
          message.textContent = NO_AUDIO;
          return;
        }
        context = new Context();
        master = context.createGain();
        master.gain.value = 0.25;
        master.connect(context.destination);
      }
      if (context.state === "suspended") {
        const token = session;
        starting = true;
        try {
          await context.resume();
        } finally {
          starting = false;
        }
        if (token !== session) return;
      }
      if (offset >= duration) offset = 0;
      next = notes.findIndex((note) => note.time + note.duration > offset);
      if (next < 0) next = notes.length;
      startedAt = context.currentTime + START_DELAY_S;
      setPlaying(true);
      schedule();
      ticker = setInterval(schedule, TICK_MS);
      animate();
    }

    function pause() {
      if (starting) session += 1;
      if (!playing) return;
      offset = Math.max(0, Math.min(now(), duration));
      setPlaying(false);
      halt();
      showPosition(offset);
    }

    // The end of the piece: the last notes are left to fade out by themselves.
    function finish() {
      setPlaying(false);
      clearInterval(ticker);
      cancelAnimationFrame(frame);
      ticker = null;
      frame = null;
      offset = 0;
      showPosition(0);
    }

    function stop() {
      session += 1;
      setPlaying(false);
      halt();
      offset = 0;
      showPosition(0);
    }

    function clear() {
      stop();
      notes = [];
      duration = 0;
      playButton.disabled = true;
      stopButton.disabled = true;
      position.disabled = true;
      position.max = "0";
      message.textContent = "";
      playback.clear();
      showPosition(0);
    }

    async function load(url, run) {
      clear();
      loading += 1;
      const mine = loading;
      message.textContent = "Loading the MIDI…";
      try {
        const [response] = await Promise.all([fetch(url, { cache: "no-store" }), loadScript(VENDOR.midi)]);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const midi = new window.Midi(await response.arrayBuffer());
        if (run !== generation || mine !== loading) return;
        const music = window.Tracker.read(midi);
        ({ notes, duration } = music);
        if (notes.length) playback.load(music);
        preview.hasNotes(notes.length > 0);
      } catch {
        if (run === generation && mine === loading) {
          message.textContent = NO_PLAYBACK;
          preview.hasNotes(false);
        }
        return;
      }
      message.textContent = "";
      position.max = String(duration);
      playButton.disabled = notes.length === 0;
      stopButton.disabled = notes.length === 0;
      position.disabled = notes.length === 0;
      showPosition(0);
    }

    playButton.addEventListener("click", () => (playing || starting ? pause() : play()));
    stopButton.addEventListener("click", stop);
    position.addEventListener("input", () => {
      const target = Number(position.value);
      const wasPlaying = playing;
      if (wasPlaying) {
        setPlaying(false);
        halt();
      }
      offset = target;
      showPosition(target);
      if (wasPlaying) play();
    });

    return { load, clear };
  })();

  // The tempo and instrument controls: a change makes the MIDI again on the server, from the
  // recognised MusicXML, and the player reloads it. One request is in flight at a time; changes
  // made meanwhile are sent together once it returns, so the last choice is the one kept.
  const midiOptions = (() => {
    const tempoInput = $("tempo");
    const instrument = $("instrument");
    const message = $("options-message");
    const clamp = (bpm) => Math.min(TEMPO_MAX, Math.max(TEMPO_MIN, Math.round(bpm)));
    let job = null;
    let run = 0;
    let scoreTempo = null; // the score's own tempo, as the control shows it
    let tempoChoice = null; // the tempo asked for; null keeps the score's own
    let busy = false;
    let pending = false;

    function clear() {
      job = null;
      pending = false;
      tempoInput.value = "";
      instrument.value = "";
      message.textContent = "";
    }

    function load(next, generationRun) {
      clear();
      job = next;
      run = generationRun;
      const own = Number(next.score_tempo_bpm);
      scoreTempo = next.score_tempo_bpm != null && Number.isFinite(own) && own > 0 ? clamp(own) : null;
      const chosen = next.options && next.options.tempo_bpm;
      // A tempo from the upload may be outside what the control offers.
      tempoChoice = chosen != null ? clamp(chosen) : null;
      const shown = tempoChoice != null ? tempoChoice : scoreTempo;
      tempoInput.value = shown != null ? String(shown) : "";
      const program = next.options && next.options.instrument_program;
      instrument.value = program != null ? String(program) : "";
      // A program the list doesn't offer (from an older API call) shows as "Keep original".
      if (instrument.selectedIndex < 0) instrument.value = "";
    }

    function tempoChanged() {
      if (!job) return;
      const text = tempoInput.value.trim();
      if (text === "") {
        tempoChoice = null;
        if (scoreTempo != null) tempoInput.value = String(scoreTempo);
      } else {
        const bpm = Number(text);
        if (!Number.isFinite(bpm) || bpm < TEMPO_MIN || bpm > TEMPO_MAX) {
          message.textContent = `Tempo must be from ${TEMPO_MIN} to ${TEMPO_MAX} beats a minute.`;
          return;
        }
        tempoChoice = bpm;
      }
      send();
    }

    async function send() {
      if (!job) return;
      if (busy) {
        pending = true;
        return;
      }
      const current = job;
      const mine = run;
      busy = true;
      message.textContent = "Updating the MIDI…";
      let text = "MIDI updated.";
      let updated = false;
      try {
        const response = await fetch(`/api/jobs/${encodeURIComponent(current.id)}/midi`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            tempo_bpm: tempoChoice,
            instrument_program: instrument.value === "" ? null : Number(instrument.value),
          }),
        });
        if (response.ok) updated = true;
        else text = await errorMessage(response);
      } catch {
        text = NETWORK_ERROR;
      } finally {
        busy = false;
      }
      if (pending) {
        pending = false;
        send();
        return;
      }
      if (mine !== generation || job !== current) return;
      message.textContent = text;
      if (updated) player.load(current.downloads.midi, mine);
    }

    tempoInput.addEventListener("change", tempoChanged);
    instrument.addEventListener("change", send);
    return { load, clear };
  })();

  // In the desktop app's window the app itself asks where to save and writes the file: the
  // window's own downloads fail without a word when a file is to be replaced. Opened in a
  // browser instead, the app answers 501 and the link downloads as it does on a server.
  let savesItself = body.dataset.desktop === "true";
  async function saveFile(link, kind) {
    const run = generation;
    const message = $("save-message");
    message.textContent = "";
    let text = "";
    try {
      const response = await fetch(`/desktop/save/${encodeURIComponent(current)}/${kind}`, {
        method: "POST",
      });
      if (response.status === 501) {
        savesItself = false;
        link.click();
      } else if (response.ok) {
        const { saved } = await response.json();
        if (saved) text = `Saved ${saved}.`;
      } else {
        text = await errorMessage(response);
      }
    } catch {
      text = NETWORK_ERROR;
    }
    if (run === generation) message.textContent = text;
  }
  for (const kind of ["midi", "musicxml"]) {
    const link = $(`download-${kind}`);
    link.addEventListener("click", (event) => {
      if (!savesItself || !current) return;
      event.preventDefault();
      saveFile(link, kind);
    });
  }

  async function deleteFiles(button, message) {
    const jobId = current;
    if (!jobId) return;
    const run = generation;
    button.disabled = true;
    message.textContent = "Deleting your files…";
    let text;
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
      // Gone already, whether expired or deleted from another tab, is as good.
      if (response.ok || response.status === 404 || response.status === 410) {
        if (run !== generation) return;
        reset();
        notice("Your files have been deleted.");
        announce("Your files have been deleted.");
        return;
      }
      text = await errorMessage(response);
    } catch {
      text = NETWORK_ERROR;
    } finally {
      button.disabled = false;
    }
    if (run === generation) message.textContent = text;
  }

  for (const [button, message] of [
    ["delete", "delete-message"],
    ["delete-failed", "delete-failed-message"],
  ]) {
    $(button).addEventListener("click", () => deleteFiles($(button), $(message)));
  }

  function retryOrFail(jobId, run, message) {
    pollFailures += 1;
    if (pollFailures >= MAX_POLL_FAILURES) {
      fail(message);
      return;
    }
    $("stage").textContent = "Lost the connection; trying again…";
    announce("Lost the connection; trying again…");
    timer = setTimeout(() => poll(jobId, run), POLL_MS);
  }

  // Server errors and rate limits may pass, like a dropped connection; other refusals won't.
  const retryable = (status) => status >= 500 || status === 429;

  async function poll(jobId, run) {
    let response;
    let job;
    try {
      response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { cache: "no-store" });
      if (response.ok) job = await response.json();
    } catch {
      if (run === generation) retryOrFail(jobId, run, NETWORK_ERROR);
      return;
    }
    if (run !== generation) return;
    if (!response.ok) {
      const message = await errorMessage(response);
      if (run !== generation) return;
      if (retryable(response.status)) retryOrFail(jobId, run, message);
      else fail(message);
      return;
    }
    pollFailures = 0;
    if (job.status === "done") {
      showDone(job);
    } else if (job.status === "failed") {
      current = job.id;
      fail(job.error || "This file couldn't be converted.");
    } else {
      showProgress(job.status === "queued" ? "queued" : job.stage, job);
      timer = setTimeout(() => poll(jobId, run), POLL_MS);
    }
  }

  function follow(jobId) {
    generation += 1;
    current = null;
    stopPolling();
    player.clear();
    preview.clear();
    midiOptions.clear();
    pollFailures = 0;
    poll(jobId, generation);
  }

  const sizeText = (bytes) =>
    bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.ceil(bytes / 1024)} KB`;

  function fileButton(text, label, onClick, disabled) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button secondary";
    button.textContent = text;
    button.setAttribute("aria-label", label);
    button.disabled = disabled;
    button.addEventListener("click", onClick);
    return button;
  }

  // Show the chosen files; `focus` names the button to focus afterwards, as [index, action].
  function renderChosen(focus) {
    const list = $("chosen-list");
    list.replaceChildren();
    chosen.forEach((file, index) => {
      const item = document.createElement("li");
      const row = document.createElement("div");
      row.className = "chosen-file";
      const name = document.createElement("span");
      name.className = "chosen-name";
      name.textContent = file.name;
      const size = document.createElement("span");
      size.className = "chosen-size";
      size.textContent = sizeText(file.size);
      const up = fileButton("Up", `Move ${file.name} up`, () => moveFile(index, -1), index === 0);
      up.dataset.action = "up";
      const down = fileButton(
        "Down",
        `Move ${file.name} down`,
        () => moveFile(index, 1),
        index === chosen.length - 1,
      );
      down.dataset.action = "down";
      const remove = fileButton("Remove", `Remove ${file.name}`, () => removeFile(index), false);
      remove.dataset.action = "remove";
      row.append(name, size, up, down, remove);
      item.append(row);
      list.append(item);
    });
    $("chosen").hidden = chosen.length === 0;
    const trouble = chosen.length ? Files.problem(chosen, limits) : null;
    $("chosen-problem").textContent = trouble || "";
    $("convert").disabled = chosen.length === 0 || Boolean(trouble);
    if (focus) {
      const [index, action] = focus;
      const item = list.children[index];
      let target = item && item.querySelector(`[data-action="${action}"]`);
      // At either end the button just used is disabled; its row's other one takes the focus.
      if (target && target.disabled) target = item.querySelector('[data-action="remove"]');
      if (target) target.focus();
      else if (chosen.length) $("chosen-heading").focus();
      else input.focus();
    }
  }

  function moveFile(index, step) {
    chosen = Files.move(chosen, index, step);
    reordered = true;
    const to = Math.min(Math.max(index + step, 0), chosen.length - 1);
    renderChosen([to, step < 0 ? "up" : "down"]);
    announce(`${chosen[to].name} is now file ${to + 1} of ${chosen.length}.`);
  }

  function removeFile(index) {
    const [gone] = chosen.splice(index, 1);
    renderChosen([Math.min(index, chosen.length - 1), "remove"]);
    announce(`Removed ${gone.name}.`);
  }

  // Add files to the list, which stays sorted by name until the person moves a file; after
  // that, new files are added at the end, sorted among themselves.
  function choose(files) {
    if (!files || !files.length) return;
    chosen = reordered ? [...chosen, ...Files.byName(files)] : Files.byName([...chosen, ...files]);
    notice("");
    renderChosen();
    $("chosen-heading").focus();
    // A problem is read out by its own alert.
    if (!Files.problem(chosen, limits)) {
      announce(`${chosen.length} ${chosen.length === 1 ? "file" : "files"} chosen.`);
    }
  }

  async function upload(files) {
    if (!files.length) return;
    const trouble = Files.problem(files, limits);
    if (trouble) {
      renderChosen();
      return;
    }
    generation += 1;
    const run = generation;
    current = null;
    stopPolling();
    notice("");
    $("file-name").textContent =
      files.length === 1 ? files[0].name : `${files[0].name} and ${files.length - 1} more`;
    $("stage").textContent = "Uploading…";
    showSteps(null);
    $("pages").textContent = "";
    show("progress", true);
    announce("Uploading…");

    const form = new FormData();
    for (const file of files) form.append("file", file);
    const pages = $("pages-choice").value.trim();
    if (pages) form.append("pages", pages);
    let response;
    let job;
    try {
      response = await fetch("/api/jobs", { method: "POST", body: form });
      if (response.ok) job = await response.json();
    } catch {
      if (run === generation) fail(NETWORK_ERROR);
      return;
    }
    if (run !== generation) return;
    if (!response.ok) {
      const message = await errorMessage(response);
      if (run === generation) fail(message);
      return;
    }
    chosen = [];
    reordered = false;
    renderChosen();
    setHash(job.id);
    pollFailures = 0;
    poll(job.id, run);
  }

  input.addEventListener("change", () => {
    choose(input.files);
    // So the same file can be chosen again after it is removed.
    input.value = "";
  });
  $("convert").addEventListener("click", () => upload(chosen));
  $("clear").addEventListener("click", () => {
    chosen = [];
    reordered = false;
    renderChosen();
    input.focus();
  });

  for (const button of document.querySelectorAll(".again")) {
    // From the failed screen, a refused upload's files are still listed to fix and send again.
    button.addEventListener("click", () => reset(Boolean(button.closest("#failed"))));
  }

  for (const type of ["dragenter", "dragover"]) {
    drop.addEventListener(type, (event) => {
      event.preventDefault();
      drop.classList.add("dragging");
    });
  }
  for (const type of ["dragleave", "drop"]) {
    drop.addEventListener(type, (event) => {
      event.preventDefault();
      if (type === "dragleave" && drop.contains(event.relatedTarget)) return;
      drop.classList.remove("dragging");
    });
  }
  drop.addEventListener("drop", (event) => {
    const files = event.dataTransfer && event.dataTransfer.files;
    if (files && files.length) choose(files);
  });
  // A file dropped beside the drop area shouldn't make the browser navigate away to it.
  window.addEventListener("dragover", (event) => event.preventDefault());
  window.addEventListener("drop", (event) => event.preventDefault());

  window.addEventListener("hashchange", () => {
    const jobId = jobFromHash();
    if (jobId) follow(jobId);
    else reset();
  });

  const initial = jobFromHash();
  if (initial) {
    $("file-name").textContent = "";
    show("progress");
    follow(initial);
  }
})();
