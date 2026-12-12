(() => {
  "use strict";

  for (const item of document.querySelectorAll(".review-item")) {
    const switches = item.querySelectorAll("[data-pane]");
    item.dataset.pane = "materials";
    for (const button of switches) {
      button.addEventListener("click", () => {
        item.dataset.pane = button.dataset.pane;
        for (const other of switches) {
          other.setAttribute("aria-pressed", String(button === other));
        }
      });
    }

    const viewer = item.querySelector(".material-viewer");
    for (const link of item.querySelectorAll(".material-preview")) {
      link.addEventListener("click", (event) => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (link.hasAttribute("aria-current")) return;
        item.querySelector(".material-preview[aria-current]")?.removeAttribute("aria-current");
        link.setAttribute("aria-current", "true");
        const pdf = link.dataset.type === "application/pdf";
        const preview = document.createElement(pdf ? "iframe" : "img");
        preview.title = link.dataset.name;
        if (!pdf) {
          preview.alt = link.dataset.name;
          preview.addEventListener("error", () => {
            viewer.textContent = "图片无法预览，请下载后查看。";
          });
        }
        preview.src = link.href;
        viewer.replaceChildren(preview);
        viewer.scrollIntoView({block: "nearest"});
      });
    }
  }

  const expertForm = document.querySelector(".expert-form[data-dirty-guard]");
  if (expertForm) {
    function openLinkedOpinion() {
      const item = document.getElementById(location.hash.slice(1));
      item?.querySelector('.review-switch [data-pane="opinion"]')?.click();
    }
    openLinkedOpinion();
    window.addEventListener("hashchange", openLinkedOpinion);
    document.querySelectorAll("#submit-modal .code-link").forEach((link) => {
      link.addEventListener("click", () => {
        window.TRL.closeModal(link.closest(".modal-backdrop"));
      });
    });
    expertForm.addEventListener("input", () => {
      document.querySelector("[data-save-note]").textContent = "有未保存的意见";
      document.querySelector('[data-modal-open="submit-modal"]').disabled = true;
    });
  }

  const decision = document.querySelector(".decision-form");
  if (decision) {
    const {result, reason, feedback} = decision.elements;
    function updateRequirements() {
      const consensus = decision.dataset.consensus;
      reason.required = !consensus || result.value !== consensus;
      feedback.required = result.value === "fail";
      feedback.closest(".field").hidden = !feedback.required;
      for (const field of [reason, feedback]) {
        field.setCustomValidity(field.required && !field.value.trim() ? "请填写此项。" : "");
      }
    }
    decision.addEventListener("input", updateRequirements);
    updateRequirements();
  }

  window.addEventListener("beforeunload", (event) => {
    if (document.querySelector('form[data-dirty-guard][data-dirty="1"]')) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
})();
