"use strict";

// Local JavaScript for the LAN UI; no external assets are loaded.
(function () {
  const body = document.body;
  const page = body.dataset.page || "base";
  const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  const DAY_LABELS = {
    mon: "Monday",
    tue: "Tuesday",
    wed: "Wednesday",
    thu: "Thursday",
    fri: "Friday",
    sat: "Saturday",
    sun: "Sunday",
  };
  const MAX_CHILDREN = Number(body.dataset.maxChildren || 2);
  const MAX_ACTIVITIES = Number(body.dataset.maxActivities || 3);
  const MAX_ACTIVITY_CHARS = Number(body.dataset.maxActivityChars || 22);
  const MAX_CHILD_NAME_CHARS = Number(body.dataset.maxChildNameChars || 16);
  const MAX_UNIFORM_CHARS = Number(body.dataset.maxUniformChars || 28);

  const state = {
    config: null,
    previewUrl: null,
    unsaved: false,
  };

  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function $all(selector, root) {
    return Array.from((root || document).querySelectorAll(selector));
  }

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function setMessage(element, text, kind) {
    if (!element) return;
    element.textContent = text || "";
    element.className = "status-message" + (kind ? " " + kind : "");
  }

  function clearIssues(list) {
    if (!list) return;
    list.innerHTML = "";
    list.hidden = true;
  }

  function issuesFrom(error) {
    const payload = error && error.payload;
    if (payload && Array.isArray(payload.issues)) return payload.issues;
    if (payload && payload.error && Array.isArray(payload.error.issues)) {
      return payload.error.issues;
    }
    return [];
  }

  function renderIssues(list, issues) {
    if (!list) return;
    list.innerHTML = "";
    if (!issues || !issues.length) {
      list.hidden = true;
      return;
    }
    issues.forEach(function (issue) {
      const item = document.createElement("li");
      const path = issue && issue.path ? issue.path + ": " : "";
      const message = issue && issue.message ? issue.message : "Invalid value";
      item.textContent = path + message;
      list.appendChild(item);
    });
    list.hidden = false;
  }

  async function requestJson(url, options) {
    const response = await fetch(url, options || {});
    let payload = null;
    const contentType = response.headers.get("Content-Type") || "";
    if (contentType.indexOf("application/json") !== -1) {
      try {
        payload = await response.json();
      } catch (_error) {
        payload = null;
      }
    }
    if (!response.ok) {
      const message =
        (payload && payload.error && payload.error.message) ||
        "Request failed (HTTP " + response.status + ")";
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return payload;
  }

  function jsonOptions(method, payload) {
    return {
      method: method,
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(payload),
    };
  }

  async function loadConfig() {
    if (!state.config) {
      state.config = await requestJson("/api/config", {
        headers: { Accept: "application/json" },
      });
    }
    return state.config;
  }

  function markUnsaved() {
    state.unsaved = true;
    const indicator = $("#unsaved-indicator");
    if (indicator) indicator.hidden = false;
  }

  function markSaved() {
    state.unsaved = false;
    const indicator = $("#unsaved-indicator");
    if (indicator) indicator.hidden = true;
  }

  function showEditorError(error) {
    setMessage($("#form-message"), error.message || "Request failed", "error");
    renderIssues($("#validation-issues"), issuesFrom(error));
  }

  function clearEditorMessages() {
    setMessage($("#form-message"), "", "");
    clearIssues($("#validation-issues"));
  }

  async function showDraftPreview(draft) {
    const response = await fetch("/api/preview", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "image/png",
      },
      body: JSON.stringify(draft),
    });
    if (!response.ok) {
      let payload = null;
      try {
        payload = await response.json();
      } catch (_error) {
        payload = null;
      }
      const message =
        (payload && payload.error && payload.error.message) ||
        "Could not render the draft preview (HTTP " + response.status + ")";
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    if (state.previewUrl) URL.revokeObjectURL(state.previewUrl);
    state.previewUrl = url;
    const image = $("#draft-preview-image");
    if (image) image.src = url;
    const card = $("#draft-preview-card");
    if (card) card.hidden = false;
    const note = $("#draft-preview-note");
    const warnings = response.headers.get("X-Layout-Warnings");
    if (note) {
      note.textContent =
        warnings && warnings !== "[]"
          ? "Layout warnings: " + warnings
          : "Rendered from the same dashboard renderer with the current data.";
    }
  }

  // -- Rota editing --------------------------------------------------------

  function makeActivityRow(day, slot, value) {
    const row = document.createElement("div");
    row.className = "activity-row";
    const input = document.createElement("input");
    input.type = "text";
    input.className = "activity-input";
    input.maxLength = MAX_ACTIVITY_CHARS;
    input.autocomplete = "off";
    input.value = value || "";
    input.dataset.day = day;
    input.dataset.slot = slot;
    input.setAttribute(
      "aria-label",
      DAY_LABELS[day] + " " + (slot === "before" ? "before" : "after") + " school activity"
    );
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn small js-remove-activity";
    button.textContent = "Remove";
    row.appendChild(input);
    row.appendChild(button);
    return row;
  }

  function updateChildActivityButtons(card) {
    $all(".activity-list", card).forEach(function (list) {
      const day = list.dataset.day;
      const slot = list.dataset.slot;
      const count = list.querySelectorAll(".activity-row").length;
      const button = card.querySelector(
        '.js-add-activity[data-day="' + day + '"][data-slot="' + slot + '"]'
      );
      if (button) button.disabled = count >= MAX_ACTIVITIES;
    });
  }

  function refreshChildHeadings() {
    $all(".child-card").forEach(function (card, index) {
      const heading = card.querySelector("h2");
      if (heading) heading.textContent = "Child " + (index + 1);
    });
  }

  function updateAddChildState() {
    const count = $all(".child-card").length;
    const addButton = $("#add-child");
    if (addButton) addButton.disabled = count >= MAX_CHILDREN;
    const emptyCard = $("#no-children-card");
    if (emptyCard) emptyCard.hidden = count > 0;
  }

  function buildChildCard(child) {
    const card = document.createElement("section");
    card.className = "card child-card";
    card.dataset.childId = child.id;

    const header = document.createElement("div");
    header.className = "card-head";
    const heading = document.createElement("h2");
    heading.textContent = "Child";
    const removeButton = document.createElement("button");
    removeButton.type = "button";
    removeButton.className = "btn small danger js-remove-child";
    removeButton.textContent = "Remove child";
    header.appendChild(heading);
    header.appendChild(removeButton);
    card.appendChild(header);

    const nameLabel = document.createElement("label");
    nameLabel.className = "field";
    nameLabel.appendChild(document.createTextNode("Name "));
    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.className = "child-name";
    nameInput.maxLength = MAX_CHILD_NAME_CHARS;
    nameInput.autocomplete = "off";
    nameInput.value = child.name || "";
    nameLabel.appendChild(nameInput);
    card.appendChild(nameLabel);

    const idHint = document.createElement("p");
    idHint.className = "hint";
    idHint.appendChild(document.createTextNode("Stable id: "));
    const idCode = document.createElement("code");
    idCode.className = "child-id-label";
    idCode.textContent = child.id;
    idHint.appendChild(idCode);
    card.appendChild(idHint);

    const wrap = document.createElement("div");
    wrap.className = "table-wrap";
    const table = document.createElement("table");
    table.className = "rota-table";
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    ["Day", "Uniform / what to pack", "Before school", "After school"].forEach(
      function (title) {
        const th = document.createElement("th");
        th.scope = "col";
        th.textContent = title;
        headRow.appendChild(th);
      }
    );
    thead.appendChild(headRow);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");

    DAYS.forEach(function (day) {
      const entry =
        (child.rota && child.rota[day]) || { uniform: "", before: [], after: [] };
      const row = document.createElement("tr");
      row.dataset.day = day;

      const dayHead = document.createElement("th");
      dayHead.scope = "row";
      dayHead.textContent = DAY_LABELS[day];
      row.appendChild(dayHead);

      const uniformCell = document.createElement("td");
      const uniformInput = document.createElement("input");
      uniformInput.type = "text";
      uniformInput.className = "uniform-input";
      uniformInput.dataset.day = day;
      uniformInput.maxLength = MAX_UNIFORM_CHARS;
      uniformInput.autocomplete = "off";
      uniformInput.value = entry.uniform || "";
      uniformInput.setAttribute(
        "aria-label",
        DAY_LABELS[day] + " uniform / what to pack"
      );
      uniformCell.appendChild(uniformInput);
      row.appendChild(uniformCell);

      ["before", "after"].forEach(function (slot) {
        const cell = document.createElement("td");
        const list = document.createElement("div");
        list.className = "activity-list";
        list.dataset.day = day;
        list.dataset.slot = slot;
        (entry[slot] || []).forEach(function (activity) {
          list.appendChild(makeActivityRow(day, slot, activity));
        });
        cell.appendChild(list);
        const addButton = document.createElement("button");
        addButton.type = "button";
        addButton.className = "btn small js-add-activity";
        addButton.dataset.day = day;
        addButton.dataset.slot = slot;
        addButton.textContent = "Add activity";
        cell.appendChild(addButton);
        row.appendChild(cell);
      });

      tbody.appendChild(row);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    card.appendChild(wrap);
    updateChildActivityButtons(card);
    return card;
  }

  function collectChildren() {
    return $all(".child-card").map(function (card) {
      const rota = {};
      DAYS.forEach(function (day) {
        const row = card.querySelector('tr[data-day="' + day + '"]');
        const uniformInput = row ? row.querySelector(".uniform-input") : null;
        const beforeList = row
          ? row.querySelector('.activity-list[data-slot="before"]')
          : null;
        const afterList = row
          ? row.querySelector('.activity-list[data-slot="after"]')
          : null;
        const readActivities = function (list) {
          if (!list) return [];
          return $all(".activity-input", list)
            .map(function (input) {
              return input.value.trim();
            })
            .filter(function (value) {
              return value.length > 0;
            });
        };
        rota[day] = {
          uniform: uniformInput ? uniformInput.value : "",
          before: readActivities(beforeList),
          after: readActivities(afterList),
        };
      });
      return {
        id: card.dataset.childId,
        name: ($(".child-name", card) || {}).value || "",
        rota: rota,
      };
    });
  }

  async function initRota() {
    await loadConfig();
    const list = $("#children-list");
    $all(".child-card").forEach(updateChildActivityButtons);

    const addChildButton = $("#add-child");
    if (addChildButton) {
      addChildButton.addEventListener("click", function () {
        const cards = $all(".child-card");
        if (cards.length >= MAX_CHILDREN) return;
        const usedIds = new Set(
          cards.map(function (card) {
            return card.dataset.childId;
          })
        );
        const usedNames = new Set(
          cards.map(function (card) {
            const input = card.querySelector(".child-name");
            return input ? input.value.trim().toLowerCase() : "";
          })
        );
        let id = null;
        for (let n = 1; n < 100; n += 1) {
          if (!usedIds.has("child-" + n)) {
            id = "child-" + n;
            break;
          }
        }
        if (!id) id = "child-" + (cards.length + 1);
        let name = "Child " + (cards.length + 1);
        let suffix = 1;
        while (usedNames.has(name.toLowerCase())) {
          suffix += 1;
          name = "Child " + (cards.length + suffix);
        }
        const rota = {};
        DAYS.forEach(function (day) {
          rota[day] = { uniform: "", before: [], after: [] };
        });
        const card = buildChildCard({ id: id, name: name, rota: rota });
        list.appendChild(card);
        refreshChildHeadings();
        updateAddChildState();
        markUnsaved();
      });
    }

    if (list) {
      list.addEventListener("click", function (event) {
        const target = event.target;
        if (!(target instanceof Element)) return;
        const addActivity = target.closest(".js-add-activity");
        if (addActivity) {
          const card = addActivity.closest(".child-card");
          const day = addActivity.dataset.day;
          const slot = addActivity.dataset.slot;
          const activityList = card.querySelector(
            '.activity-list[data-day="' + day + '"][data-slot="' + slot + '"]'
          );
          if (
            activityList &&
            activityList.querySelectorAll(".activity-row").length < MAX_ACTIVITIES
          ) {
            const row = makeActivityRow(day, slot, "");
            activityList.appendChild(row);
            updateChildActivityButtons(card);
            const input = row.querySelector(".activity-input");
            if (input) input.focus();
            markUnsaved();
          }
          return;
        }
        const removeActivity = target.closest(".js-remove-activity");
        if (removeActivity) {
          const row = removeActivity.closest(".activity-row");
          const card = removeActivity.closest(".child-card");
          if (row) row.remove();
          if (card) updateChildActivityButtons(card);
          markUnsaved();
          return;
        }
        const removeChild = target.closest(".js-remove-child");
        if (removeChild) {
          const card = removeChild.closest(".child-card");
          if (card) card.remove();
          refreshChildHeadings();
          updateAddChildState();
          markUnsaved();
        }
      });
    }
    updateAddChildState();
  }

  // -- Stations editing ----------------------------------------------------

  async function initStations() {
    await loadConfig();
    const list = $("#stations-list");
    if (list) {
      list.addEventListener("click", function (event) {
        const target = event.target;
        if (!(target instanceof Element)) return;
        const up = target.closest(".js-move-up");
        const down = target.closest(".js-move-down");
        if (!up && !down) return;
        const row = target.closest(".station-row");
        if (!row) return;
        if (up) {
          const previous = row.previousElementSibling;
          if (previous) list.insertBefore(row, previous);
        } else {
          const next = row.nextElementSibling;
          if (next) list.insertBefore(next, row);
        }
        markUnsaved();
      });
    }

    const addHubButton = $("#add-hub");
    const hubInput = $("#new-hub-crs");
    if (addHubButton && hubInput) {
      addHubButton.addEventListener("click", function () {
        const code = hubInput.value.trim().toUpperCase();
        if (!/^[A-Z]{3}$/.test(code)) {
          setMessage($("#form-message"), "Hub CRS must be three letters (for example EUS).", "error");
          return;
        }
        const existing = $all(".hub-checkbox").find(function (box) {
          return box.value === code;
        });
        if (existing) {
          existing.checked = true;
        } else {
          const label = document.createElement("label");
          label.className = "hub-check";
          const checkbox = document.createElement("input");
          checkbox.type = "checkbox";
          checkbox.className = "hub-checkbox";
          checkbox.value = code;
          checkbox.checked = true;
          const strong = document.createElement("strong");
          strong.textContent = code;
          label.appendChild(checkbox);
          label.appendChild(strong);
          label.appendChild(document.createTextNode(" \u2013 Custom hub"));
          $("#hub-list").appendChild(label);
        }
        hubInput.value = "";
        markUnsaved();
      });
    }
  }

  // -- Weather editing -----------------------------------------------------

  function updateWeatherMode(card) {
    const checked = card.querySelector(".location-mode:checked");
    const mode = checked ? checked.value : "postcode";
    $all("[data-fields]", card).forEach(function (block) {
      block.hidden = block.dataset.fields !== mode;
    });
  }

  async function lookupPostcode(card) {
    const input = card.querySelector(".location-postcode");
    const msg = card.querySelector(".lookup-message");
    if (!input) return;
    const postcode = input.value.trim();
    if (!postcode) {
      setMessage(msg, "Enter a UK postcode to look up.", "error");
      return;
    }
    setMessage(msg, "Looking up " + postcode + "...", "");
    try {
      const result = await requestJson(
        "/api/postcode/lookup",
        jsonOptions("POST", { postcode: postcode })
      );
      input.value = result.postcode;
      const coords = Number(result.latitude).toFixed(6) + ", " + Number(result.longitude).toFixed(6);
      const coordsEl = card.querySelector(".resolved-coords");
      if (coordsEl) coordsEl.textContent = coords;
      const statusEl = card.querySelector(".resolution-status");
      if (statusEl) {
        statusEl.textContent = "(" + (result.cached ? "cached" : "resolved") + ")";
      }
      setMessage(
        msg,
        "Resolved " +
          result.postcode +
          " to " +
          coords +
          (result.cached ? " (cached)" : "") +
          ". Save and apply to use it.",
        "success"
      );
    } catch (error) {
      const details = issuesFrom(error)
        .map(function (issue) {
          return (issue.path ? issue.path + ": " : "") + issue.message;
        })
        .join("; ");
      setMessage(
        msg,
        (error.message || "Postcode lookup failed") +
          (details ? " (" + details + ")" : "") +
          " The saved config is unchanged; you can use manual coordinates instead.",
        "error"
      );
    }
  }

  function usePostcode(card, postcode) {
    const input = card.querySelector(".location-postcode");
    const modePostcode = card.querySelector('.location-mode[value="postcode"]');
    if (input) input.value = postcode;
    if (modePostcode) modePostcode.checked = true;
    updateWeatherMode(card);
    markUnsaved();
    return lookupPostcode(card);
  }

  async function initWeather() {
    await loadConfig();
    $all(".weather-location").forEach(function (card) {
      updateWeatherMode(card);
      $all(".location-mode", card).forEach(function (radio) {
        radio.addEventListener("change", function () {
          updateWeatherMode(card);
        });
      });
      const lookupButton = card.querySelector(".js-lookup-postcode");
      if (lookupButton) {
        lookupButton.addEventListener("click", function () {
          lookupPostcode(card);
        });
      }
      const kensington = card.querySelector(".js-kensington");
      if (kensington) {
        kensington.addEventListener("click", function () {
          usePostcode(card, "W8 5SE");
        });
      }
      const londonBridge = card.querySelector(".js-london-bridge");
      if (londonBridge) {
        londonBridge.addEventListener("click", function () {
          usePostcode(card, "SE1 9SP");
        });
      }
    });
  }

  // -- Settings editing ----------------------------------------------------

  async function initSettings() {
    await loadConfig();
  }

  // -- Draft collection ----------------------------------------------------

  function collectDraft() {
    const draft = clone(state.config);
    if (page === "rota") {
      draft.children = collectChildren();
      return draft;
    }
    if (page === "stations") {
      draft.trains.stations = $all(".station-row").map(function (row) {
        const crsInput = row.querySelector(".station-crs");
        const labelInput = row.querySelector(".station-label");
        const maxSelect = row.querySelector(".station-max");
        const enabledInput = row.querySelector(".station-enabled");
        return {
          crs: crsInput ? crsInput.value.trim().toUpperCase() : "",
          label: labelInput ? labelInput.value : "",
          max_departures: maxSelect ? Number(maxSelect.value) : 1,
          enabled: enabledInput ? enabledInput.checked : false,
        };
      });
      draft.trains.central_london_crs = $all(".hub-checkbox")
        .filter(function (box) {
          return box.checked;
        })
        .map(function (box) {
          return box.value.trim().toUpperCase();
        });
      return draft;
    }
    if (page === "weather") {
      $all(".weather-location").forEach(function (card) {
        const id = card.dataset.locationId;
        const labelInput = card.querySelector(".location-label");
        const checked = card.querySelector(".location-mode:checked");
        const mode = checked ? checked.value : "postcode";
        const location = { label: labelInput ? labelInput.value : "" };
        if (mode === "postcode") {
          const input = card.querySelector(".location-postcode");
          location.postcode = input ? input.value : "";
        } else {
          const latInput = card.querySelector(".location-lat");
          const lonInput = card.querySelector(".location-lon");
          const parseCoordinate = function (input) {
            if (!input || input.value.trim() === "") return null;
            const value = Number(input.value);
            return Number.isFinite(value) ? value : null;
          };
          location.latitude = parseCoordinate(latInput);
          location.longitude = parseCoordinate(lonInput);
        }
        draft.weather.locations[id] = location;
      });
      return draft;
    }
    if (page === "settings") {
      const fullInput = $("#full-refresh-minutes");
      const weatherInput = $("#weather-refresh-minutes");
      const parseInteger = function (input) {
        if (!input || input.value.trim() === "") return null;
        const value = Number(input.value);
        return Number.isFinite(value) ? value : null;
      };
      draft.display.full_refresh_minutes = parseInteger(fullInput);
      draft.weather.refresh_minutes = parseInteger(weatherInput);
      return draft;
    }
    return draft;
  }

  function bindEditor() {
    const previewButton = $("#preview-draft");
    const saveButton = $("#save-config");
    const main = $("main");

    if (previewButton) {
      previewButton.addEventListener("click", async function () {
        clearEditorMessages();
        try {
          const draft = collectDraft();
          await showDraftPreview(draft);
          setMessage($("#form-message"), "Draft preview updated.", "success");
        } catch (error) {
          showEditorError(error);
        }
      });
    }

    if (saveButton) {
      saveButton.addEventListener("click", async function () {
        clearEditorMessages();
        try {
          const draft = collectDraft();
          const result = await requestJson("/api/config", jsonOptions("PUT", draft));
          state.config = result.config || draft;
          markSaved();
          setMessage(
            $("#form-message"),
            "Saved. The display refresh has been requested.",
            "success"
          );
          try {
            await showDraftPreview(state.config);
          } catch (_previewError) {
            // The save succeeded; a preview failure should not hide that.
          }
        } catch (error) {
          showEditorError(error);
        }
      });
    }

    if (main) {
      main.addEventListener("input", function (event) {
        if (event.target && event.target.closest && event.target.closest(".card")) {
          markUnsaved();
        }
      });
      main.addEventListener("change", markUnsaved);
    }
  }

  // -- Status / preview ----------------------------------------------------

  function setText(selector, value) {
    const element = $(selector);
    if (element) element.textContent = value === null || value === undefined ? "\u2014" : String(value);
  }

  function updateStatusPage(status) {
    setText("#web-url", status.web_url || "Wi-Fi not connected");
    setText("#display-running", status.running ? "yes" : "no");
    setText("#clock-state", status.clock_synced ? "synced" : "waiting for network time");
    setText("#refresh-count", status.refresh_count);
    setText(
      "#last-refresh",
      status.last_refresh_at
        ? status.last_refresh_at +
            (status.last_refresh_action
              ? " \u00b7 " + status.last_refresh_action + " (" + status.last_refresh_reason + ")"
              : "")
        : "never"
    );
    setText("#next-refresh", status.next_refresh_at || "\u2014");
    setText(
      "#last-duration",
      status.last_duration_ms !== null && status.last_duration_ms !== undefined
        ? Math.round(status.last_duration_ms) + " ms"
        : "\u2014"
    );
    setText("#train-key", status.trains_configured ? "configured" : "not configured");
    setText("#config-revision", status.config ? status.config.revision : "");
    if (status.config) {
      setText(
        "#config-last-applied",
        status.config.last_applied_at
          ? status.config.last_applied_at +
              (status.config.last_applied_source
                ? " (" + status.config.last_applied_source + ")"
                : "")
          : "\u2014"
      );
      setText(
        "#config-boot-backup",
        status.config.boot_used_backup ? "yes, used last-good backup" : "no"
      );
    }

    const weather = status.weather || {};
    ["home", "central_london"].forEach(function (locationId) {
      const section = weather[locationId] || {};
      setText("#weather-" + locationId + "-status", section.status || "pending");
      setText("#weather-" + locationId + "-updated", section.last_success_at || "never");
      setText("#weather-" + locationId + "-mode", section.mode || "postcode");
      let resolutionText = "not resolved yet";
      if (section.resolution) {
        resolutionText = section.resolution.status || "pending";
        if (section.resolution.coordinates) {
          resolutionText +=
            " (" +
            Number(section.resolution.coordinates.latitude).toFixed(4) +
            ", " +
            Number(section.resolution.coordinates.longitude).toFixed(4) +
            ")";
        }
      }
      setText("#weather-" + locationId + "-resolution", resolutionText);
      setText("#weather-" + locationId + "-error", section.last_error || "none");
    });

    const stations = (status.trains && status.trains.stations) || {};
    Object.keys(stations).forEach(function (crs) {
      const section = stations[crs];
      setText("#station-" + crs + "-status", section.status);
      setText("#station-" + crs + "-updated", section.last_success_at || "never");
      setText("#station-" + crs + "-error", section.last_error || "none");
    });

    const errorList = $("#error-list");
    if (errorList) {
      errorList.innerHTML = "";
      const errors = status.errors || [];
      if (!errors.length) {
        const item = document.createElement("li");
        item.className = "muted";
        item.textContent = "No current errors.";
        errorList.appendChild(item);
      } else {
        errors.forEach(function (entry) {
          const item = document.createElement("li");
          const source = document.createElement("strong");
          source.textContent = entry.source || "error";
          item.appendChild(source);
          item.appendChild(document.createTextNode(": " + (entry.message || "")));
          errorList.appendChild(item);
        });
      }
    }
  }

  async function initStatus() {
    const refreshMessage = $("#refresh-message");

    async function refreshPreview() {
      try {
        const response = await fetch("/api/preview", {
          headers: { Accept: "image/png" },
        });
        if (!response.ok) return;
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        if (state.previewUrl) URL.revokeObjectURL(state.previewUrl);
        state.previewUrl = url;
        const image = $("#preview-image");
        if (image) image.src = url;
      } catch (_error) {
        // Keep the previous preview image; status polling reports errors.
      }
    }

    async function refreshStatus() {
      try {
        const status = await requestJson("/api/status", {
          headers: { Accept: "application/json" },
        });
        updateStatusPage(status);
      } catch (error) {
        setMessage(refreshMessage, error.message || "Could not load status", "error");
      }
    }

    const refreshButton = $("#refresh-now");
    if (refreshButton) {
      refreshButton.addEventListener("click", async function () {
        refreshButton.disabled = true;
        setMessage(refreshMessage, "Requesting a refresh...", "");
        try {
          await requestJson("/api/refresh", jsonOptions("POST", {}));
          setMessage(refreshMessage, "Refresh requested. The display will update shortly.", "success");
          await refreshStatus();
          await refreshPreview();
        } catch (error) {
          setMessage(refreshMessage, error.message || "Refresh request failed", "error");
        } finally {
          refreshButton.disabled = false;
        }
      });
    }

    await refreshStatus();
    await refreshPreview();
    window.setInterval(refreshStatus, 5000);
    window.setInterval(refreshPreview, 15000);
  }

  // -- Backup / restore ----------------------------------------------------

  function initBackup() {
    const fileInput = $("#backup-file");
    const restoreButton = $("#restore-backup");
    const message = $("#restore-message");
    const issues = $("#restore-issues");
    if (!restoreButton || !fileInput) return;

    restoreButton.addEventListener("click", async function () {
      clearIssues(issues);
      setMessage(message, "", "");
      const file = fileInput.files && fileInput.files[0];
      if (!file) {
        setMessage(message, "Choose a backup JSON file first.", "error");
        return;
      }
      let parsed;
      try {
        parsed = JSON.parse(await file.text());
      } catch (error) {
        setMessage(message, "That file is not valid JSON: " + error.message, "error");
        return;
      }
      const confirmed = window.confirm(
        "Restore " +
          file.name +
          "? This replaces the current configuration and triggers a full display refresh."
      );
      if (!confirmed) return;
      restoreButton.disabled = true;
      try {
        const result = await requestJson(
          "/api/config/restore",
          jsonOptions("POST", parsed)
        );
        setMessage(
          message,
          "Backup restored. Config revision " +
            result.revision +
            " applied and a full display refresh was requested.",
          "success"
        );
      } catch (error) {
        setMessage(message, error.message || "Restore failed", "error");
        renderIssues(issues, issuesFrom(error));
      } finally {
        restoreButton.disabled = false;
      }
    });
  }

  // -- Boot ----------------------------------------------------------------

  async function init() {
    try {
      if (page === "status") {
        await initStatus();
        return;
      }
      if (page === "backup") {
        initBackup();
        return;
      }
      if (page === "rota") {
        await initRota();
      } else if (page === "stations") {
        await initStations();
      } else if (page === "weather") {
        await initWeather();
      } else if (page === "settings") {
        await initSettings();
      } else {
        await loadConfig();
      }
      bindEditor();
    } catch (error) {
      const messageElement = $("#form-message") || $("#refresh-message");
      if (messageElement) {
        setMessage(messageElement, error.message || "Could not load configuration", "error");
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
