// Shared files page (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// Names come from other stations: they only ever go in through textContent.
const $ = (id) => document.getElementById(id);
const DOWNLOAD = "/cgi-bin/meshchat?action=file_download&file=";

function size(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(1)} GB`;
}

function say(note, error = "") {
  $("note").textContent = note;
  $("error").textContent = error;
}

function cell(...children) {
  const td = document.createElement("td");
  td.append(...children);
  return td;
}

function deleteButton(name) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "button secondary";
  button.textContent = "Delete";
  button.setAttribute("aria-label", `Delete ${name}`);
  button.addEventListener("click", async () => {
    if (!button.dataset.sure) { // the second click deletes
      button.dataset.sure = "1";
      button.textContent = "Really delete?";
      button.className = "button danger";
      setTimeout(() => {
        delete button.dataset.sure;
        button.textContent = "Delete";
        button.className = "button secondary";
      }, 4000);
      return;
    }
    button.disabled = true;
    try {
      const reply = await fetch("/api/files/delete", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ file: name }),
      });
      const data = await reply.json();
      if (!reply.ok) throw new Error(data.error);
      say(`Deleted ${name}`);
    } catch (e) {
      say("", `Could not delete ${name}: ${e.message}`);
    }
    load();
  });
  return button;
}

async function load() {
  let data;
  try {
    const reply = await fetch("/api/files", { cache: "no-store" });
    data = await reply.json();
    if (!reply.ok) throw new Error(data.error);
  } catch (e) {
    $("error").textContent = `Could not load the file list: ${e.message}`;
    return;
  }
  $("where").textContent = `${data.zone} · ${data.node}`;
  $("room").textContent = `Up to ${data.max_mb} MB each. ${size(data.stats.files_free)} free for files. `
    + "Anyone who can open this page can download or delete files.";
  $("upload").dataset.max = data.max_mb;
  $("list").replaceChildren(...data.files.map((f) => {
    const link = document.createElement("a");
    link.textContent = f.file;
    if (f.url.startsWith(DOWNLOAD) || f.url.startsWith("http://")) link.href = f.url;
    const row = document.createElement("tr");
    row.append(cell(link), cell(size(f.size)), cell(f.local ? "This server" : f.node),
      cell(new Date(f.epoch * 1000).toLocaleString()), f.local ? cell(deleteButton(f.file)) : cell());
    return row;
  }));
  $("empty").hidden = data.files.length > 0;
}

$("upload").addEventListener("submit", (event) => {
  event.preventDefault();
  const file = $("file").files[0];
  if (!file) return;
  const max = Number(event.target.dataset.max) || 10;
  if (file.size > max * 1024 * 1024) return say("", `${file.name} is larger than ${max} MB.`);
  if (!file.size) return say("", `${file.name} is empty.`);
  const request = new XMLHttpRequest(); // fetch can't report upload progress
  const done = (note, error) => {
    $("send").disabled = false;
    $("progress").hidden = true;
    say(note, error);
    load();
  };
  request.open("POST", `/api/files?name=${encodeURIComponent(file.name)}`);
  request.setRequestHeader("Content-Type", "application/octet-stream");
  request.upload.addEventListener("progress", (e) => { if (e.lengthComputable) $("progress").value = 100 * e.loaded / e.total; });
  request.addEventListener("error", () => done("", "The upload failed; check the connection and try again."));
  request.addEventListener("load", () => {
    let data = {};
    try { data = JSON.parse(request.responseText); } catch (e) { /* not JSON */ }
    if (request.status !== 200) return done("", data.error || `The upload failed (${request.status}).`);
    $("upload").reset();
    done(`Uploaded ${data.file}`, "");
  });
  $("send").disabled = true;
  $("progress").value = 0;
  $("progress").hidden = false;
  say(`Uploading ${file.name}…`);
  request.send(file);
});

load();
setInterval(load, 30000);
