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
  const ACCEPTED = /\.(pdf|png|jpe?g)$/i;

  const $ = (id) => document.getElementById(id);
  const body = document.body;
  const maxBytes = Number(body.dataset.maxUploadBytes) || 0;
  const maxMb = body.dataset.maxUploadMb;
  const sections = { choose: $("choose"), progress: $("progress"), done: $("done"), failed: $("failed") };
  const input = $("file");
  const drop = $("drop");

  let timer = null;
  let pollFailures = 0;
  let lastAnnounced = "";
  // Bumped whenever the page starts over, so a late reply for an old job is ignored.
  let generation = 0;

  function show(name, focus) {
    for (const [key, section] of Object.entries(sections)) section.hidden = key !== name;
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
    show("failed", true);
    announce(message);
  }

  function reset() {
    generation += 1;
    stopPolling();
    setHash(null);
    input.value = "";
    lastAnnounced = "";
    $("status").textContent = "";
    show("choose");
    input.focus();
  }

  function showProgress(stage, pages) {
    show("progress", sections.progress.hidden);
    const text = STAGES[stage] || STAGES.queued;
    $("stage").textContent = text;
    $("pages").textContent = pages ? `${pages} ${pages === 1 ? "page" : "pages"}` : "";
    announce(text);
  }

  function showDone(job) {
    $("download-midi").href = job.downloads.midi;
    $("download-musicxml").href = job.downloads.musicxml;
    // Focus moves to the "Your music is ready" heading, which is read out; don't say it twice.
    lastAnnounced = "";
    $("status").textContent = "";
    show("done", true);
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
      fail(job.error || "This file couldn't be converted.");
    } else {
      showProgress(job.status === "queued" ? "queued" : job.stage, job.pages);
      timer = setTimeout(() => poll(jobId, run), POLL_MS);
    }
  }

  function follow(jobId) {
    generation += 1;
    stopPolling();
    pollFailures = 0;
    poll(jobId, generation);
  }

  async function upload(file) {
    if (!file) return;
    generation += 1;
    const run = generation;
    stopPolling();
    $("file-name").textContent = file.name;
    if (!ACCEPTED.test(file.name) && !/^(application\/pdf|image\/(png|jpeg))$/.test(file.type)) {
      fail("This file isn't a PDF, PNG or JPEG. Upload one of those.");
      return;
    }
    if (maxBytes && file.size > maxBytes) {
      fail(`This file is too large; the limit is ${maxMb} MB.`);
      return;
    }
    $("stage").textContent = "Uploading…";
    $("pages").textContent = "";
    show("progress", true);
    announce("Uploading…");

    const form = new FormData();
    form.append("file", file);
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
    setHash(job.id);
    pollFailures = 0;
    poll(job.id, run);
  }

  input.addEventListener("change", () => upload(input.files[0]));

  for (const button of document.querySelectorAll(".again")) {
    button.addEventListener("click", reset);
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
    if (files && files.length) upload(files[0]);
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
