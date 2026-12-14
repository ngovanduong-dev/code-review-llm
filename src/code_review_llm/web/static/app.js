(function () {
  function initFeedbackForms() {
    var forms = document.querySelectorAll(".feedback-form");
    forms.forEach(function (form) {
      var selectEl = form.querySelector(".fb-label-select");
      var noteEl = form.querySelector(".fb-note-input");
      var statusEl = form.querySelector(".feedback-status");
      var findingId = form.getAttribute("data-finding-id");
      if (!selectEl || !noteEl || !statusEl || !findingId) {
        return;
      }

      function syncRequired() {
        if (selectEl.value === "INVALID") {
          noteEl.setAttribute("required", "required");
        } else {
          noteEl.removeAttribute("required");
        }
      }
      selectEl.addEventListener("change", syncRequired);
      syncRequired();

      form.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        statusEl.textContent = "";
        statusEl.className = "feedback-status";
        var label = selectEl.value;
        var note = noteEl.value.trim();
        var userInput = form.querySelector("input[name='username']");
        var username = userInput ? userInput.value.trim() : "reviewer";

        if (label === "INVALID" && !note) {
          statusEl.textContent = "A non-blank reason note is required when marking a finding INVALID.";
          statusEl.classList.add("status-err");
          noteEl.focus();
          return;
        }

        try {
          var resp = await fetch("/api/findings/" + findingId + "/feedback", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              feedback_label: label,
              reason_note: note || null,
              username: username || "reviewer"
            })
          });
          var data = await resp.json();
          if (!resp.ok) {
            statusEl.textContent = data.detail || "Failed to save feedback.";
            statusEl.classList.add("status-err");
            return;
          }
          var listEl = document.getElementById("feedback-list-" + findingId);
          var emptyHint = listEl ? listEl.querySelector(".empty-fb") : null;
          if (emptyHint) {
            emptyHint.remove();
          }
          if (listEl) {
            var entry = document.createElement("div");
            entry.className = "feedback-entry";
            var badge = document.createElement("span");
            badge.className = "badge " + (label === "VALID" ? "badge-success" : label === "INVALID" ? "badge-danger" : "badge-warn");
            badge.textContent = data.feedback_label;
            var meta = document.createElement("span");
            meta.className = "meta-sub num";
            meta.textContent = "rev " + data.revision_no + " · " + data.username;
            entry.appendChild(badge);
            entry.appendChild(meta);
            if (data.reason_note) {
              var noteSpan = document.createElement("span");
              noteSpan.className = "feedback-note";
              noteSpan.textContent = data.reason_note;
              entry.appendChild(noteSpan);
            }
            listEl.prepend(entry);
          }
          noteEl.value = "";
          statusEl.textContent = "Saved revision " + data.revision_no + ".";
          statusEl.classList.add("status-ok");
        } catch (err) {
          statusEl.textContent = "Network error while saving feedback.";
          statusEl.classList.add("status-err");
        }
      });
    });
  }

  function renderJobRow(tbody, job) {
    var tr = document.createElement("tr");

    var tdId = document.createElement("td");
    tdId.setAttribute("data-label", "Job");
    tdId.className = "mono num";
    tdId.textContent = job.job_id;
    tr.appendChild(tdId);

    var tdTarget = document.createElement("td");
    tdTarget.setAttribute("data-label", "Target PR");
    tdTarget.className = "mono";
    tdTarget.textContent = job.repo_full_name + " #" + job.pr_number;
    tr.appendChild(tdTarget);

    var tdMode = document.createElement("td");
    tdMode.setAttribute("data-label", "Mode");
    tdMode.className = "mono";
    tdMode.textContent = job.mode;
    tr.appendChild(tdMode);

    var tdStatus = document.createElement("td");
    tdStatus.setAttribute("data-label", "Status");
    var badge = document.createElement("span");
    var badgeCls = "badge-neutral";
    if (job.status === "COMPLETED") {
      badgeCls = "badge-success";
    } else if (job.status === "FAILED") {
      badgeCls = "badge-danger";
    } else if (job.status === "RUNNING") {
      badgeCls = "badge-warn";
    }
    badge.className = "badge " + badgeCls;
    badge.textContent = job.status;
    tdStatus.appendChild(badge);
    tr.appendChild(tdStatus);

    var tdResult = document.createElement("td");
    tdResult.setAttribute("data-label", "Result");
    tdResult.className = "num";
    if (job.status === "COMPLETED" && job.run_id) {
      var link = document.createElement("a");
      link.className = "run-link";
      link.href = "/runs/" + job.run_id;
      link.textContent = "Run #" + job.run_id + " (" + (job.findings_count || 0) + " findings)";
      tdResult.appendChild(link);
    } else if (job.status === "FAILED") {
      tdResult.textContent = job.error_detail || "Job failed";
    } else {
      tdResult.textContent = "Processing...";
    }
    tr.appendChild(tdResult);

    tbody.appendChild(tr);
  }

  function initLiveReviewForm() {
    var form = document.getElementById("live-review-form");
    var statusEl = document.getElementById("live-review-status");
    var jobsSection = document.getElementById("live-jobs-panel");
    var jobsBody = document.getElementById("live-jobs-body");
    if (!form || !statusEl) {
      return;
    }

    var pollTimer = null;

    async function refreshJobs() {
      if (!jobsBody) {
        return;
      }
      try {
        var resp = await fetch("/api/jobs?limit=10");
        if (!resp.ok) {
          return;
        }
        var data = await resp.json();
        var jobs = data.jobs || [];
        jobsBody.textContent = "";
        if (jobsSection) {
          jobsSection.hidden = jobs.length === 0;
        }
        var hasActive = false;
        jobs.forEach(function (job) {
          if (job.status === "QUEUED" || job.status === "RUNNING") {
            hasActive = true;
          }
          renderJobRow(jobsBody, job);
        });
        if (!hasActive && pollTimer) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
      } catch (err) {
      }
    }

    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      statusEl.textContent = "Submitting review job...";
      statusEl.className = "feedback-status";

      var prUrlEl = form.querySelector("[name='pr_url']");
      var modeEl = form.querySelector("[name='mode']");
      var providerEl = form.querySelector("[name='provider']");
      var extEl = form.querySelector("[name='allow_external_llm']");
      var pubEl = form.querySelector("[name='publish']");

      var payload = {
        pr_url: prUrlEl ? prUrlEl.value.trim() : "",
        mode: modeEl ? modeEl.value : "D_HYBRID",
        provider: providerEl ? providerEl.value : "auto",
        allow_external_llm: extEl ? Boolean(extEl.checked) : true,
        publish: pubEl ? Boolean(pubEl.checked) : false,
        atomic_review: true
      };

      try {
        var resp = await fetch("/api/reviews/github", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        var data = await resp.json();
        if (!resp.ok) {
          statusEl.textContent = data.detail || "Unable to enqueue PR review.";
          statusEl.classList.add("status-err");
          return;
        }
        statusEl.textContent = "Queued job " + data.job_id + " for " + data.repo_full_name + " #" + data.pr_number + ".";
        statusEl.classList.add("status-ok");
        await refreshJobs();
        if (!pollTimer) {
          pollTimer = setInterval(refreshJobs, 2000);
        }
      } catch (err) {
        statusEl.textContent = "Network error while triggering review.";
        statusEl.classList.add("status-err");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initFeedbackForms();
    initLiveReviewForm();
  });
})();
