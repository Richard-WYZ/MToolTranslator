"use strict";

function bindEvents() {
    window.addEventListener("pagehide", function () { stopModelOperationOnExit(); });
    window.addEventListener("hashchange", function () {
        var page = location.hash.slice(1) || "translate";
        if (page !== state.page) showPage(page);
    });
    all("[data-nav]").forEach(function (node) { node.addEventListener("click", function () { navigate(node.dataset.nav); }); });
    el("btn-refresh-all").addEventListener("click", function () {
        if (state.page === "settings" && (state.settingsBusy || benchmarkIsActive())) return;
        if (state.page === "settings" && state.settingsDirty) { toast("仍有未保存的修改"); return; }
        if (state.page === "translate") refreshTranslationModels();
        else if (state.page === "review") loadReview();
        else if (state.page === "glossary") loadGlossary();
        else if (state.page === "history") loadHistory();
        else if (state.page === "settings") loadSettings(true);
        else loadModels(true);
    });
    el("btn-refresh-models").addEventListener("click", function () { refreshTranslationModels(); });
    el("btn-stop-refresh").addEventListener("click", function () { stopModelOperation(); });
    bindSettingsEvents();
    bindConnectionEvents();

    var zone = el("upload-zone");
    zone.addEventListener("click", function (event) {
        if (event.target !== el("file-input") && !zone.classList.contains("disabled")) chooseSourceFile();
    });
    zone.addEventListener("keydown", function (event) {
        if ((event.key === "Enter" || event.key === " ") && !zone.classList.contains("disabled")) {
            event.preventDefault(); chooseSourceFile();
        }
    });
    zone.addEventListener("dragover", function (event) { event.preventDefault(); zone.classList.add("dragover"); });
    zone.addEventListener("dragleave", function () { zone.classList.remove("dragover"); });
    zone.addEventListener("drop", async function (event) {
        event.preventDefault();
        zone.classList.remove("dragover");
        if (zone.classList.contains("disabled")) return;
        var file = event.dataTransfer.files[0];
        if (!file) return;
        var sourceToken = "";
        var bridge = window.pywebview && window.pywebview.api;
        if (bridge && typeof bridge.consume_dropped_file_path === "function") {
            try {
                var dropped = await bridge.consume_dropped_file_path(file.name, file.size);
                sourceToken = dropped && dropped.token ? dropped.token : "";
            } catch (error) {
                sourceToken = "";
            }
        }
        await handleFile(file, sourceToken);
    });
    el("file-input").addEventListener("change", function () { handleFile(this.files[0]); });
    el("btn-remove-file").addEventListener("click", chooseSourceFile);
    el("btn-check-existing").addEventListener("click", inspectExistingTranslations);
    el("btn-clear-file").addEventListener("click", async function () { if (await ensureCanReplaceFile()) resetFile(); });
    el("btn-preview-toggle").addEventListener("click", function () {
        el("preview-wrap").hidden = !el("preview-wrap").hidden;
        this.textContent = el("preview-wrap").hidden ? "预览" : "收起";
    });

    all('input[name="execution-profile"]').forEach(function (input) {
        input.addEventListener("change", function () {
            state.profile = input.value;
            renderProfile();
            if (input.value === "local") loadModels(false, { discoverLocal: true, refresh: true });
        });
    });
    ["model-select", "fast-model", "sensitive-model", "quality-model", "custom-concurrency", "custom-batch-size", "custom-max-chars", "custom-protocol"].forEach(function (id) {
        el(id).addEventListener("change", function () {
            if (id === "model-select" && this.value) {
                changePrimaryModel(this.value);
                return;
            }
            invalidatePreflight();
        });
    });

    el("btn-preflight").addEventListener("click", runPreflight);
    el("btn-start").addEventListener("click", startTranslation);
    el("btn-pause").addEventListener("click", pauseTranslation);
    el("btn-resume").addEventListener("click", resumeTranslation);
    el("btn-stop").addEventListener("click", stopTranslation);
    el("btn-export").addEventListener("click", function () { exportResult(); });
    el("btn-review-export").addEventListener("click", function () { exportResult(); });
    el("btn-export-original").addEventListener("click", function () { exportResult(true); });
    ["btn-show-failures", "nav-review-count"].forEach(function (id) {
        el(id).addEventListener("click", function (event) {
            event.preventDefault();
            openReviewSearch({ query: "", scope: "both", filter: "required" });
        });
    });

    el("review-filters").addEventListener("click", function (event) {
        var button = event.target.closest("[data-filter]");
        if (!button) return;
        setReviewFilter(button.dataset.filter).catch(function (error) { toast(error.message, "error"); });
    });
    el("review-queue").addEventListener("click", function (event) {
        var checkbox = event.target.closest("[data-review-check]");
        if (checkbox) {
            var row = Number(checkbox.dataset.reviewCheck);
            var selectedItem = state.review.items.find(function (item) { return item.row === row; });
            setReviewRowSelected(row, checkbox.checked, selectedItem);
            event.stopPropagation();
            return;
        }
        var item = event.target.closest("[data-review-row]");
        if (item) selectReviewRow(Number(item.dataset.reviewRow));
    });
    el("btn-review-prev").addEventListener("click", function () { loadReviewList(state.review.offset - state.review.limit).catch(function (error) { toast(error.message, "error"); }); });
    el("btn-review-next").addEventListener("click", function () { loadReviewList(state.review.offset + state.review.limit).catch(function (error) { toast(error.message, "error"); }); });
    el("review-select-page").addEventListener("change", function () { toggleCurrentReviewPage(this.checked); });
    el("btn-review-clear-selection").addEventListener("click", clearReviewSelection);
    el("review-jump-form").addEventListener("submit", function (event) { event.preventDefault(); jumpReview(); });
    el("btn-review-accept").addEventListener("click", function () { saveReview("accept"); });
    el("btn-review-draft").addEventListener("click", function () { saveReview("draft"); });
    el("btn-review-preserve").addEventListener("click", function () { saveReview("preserve"); });
    el("btn-accept-selected").addEventListener("click", acceptSelected);
    el("btn-retry-row").addEventListener("click", function () { retryTranslations("row"); });
    el("btn-retry-selected").addEventListener("click", function () { retryTranslations("selected"); });
    el("btn-retry-failures").addEventListener("click", function () { retryTranslations("filter"); });
    el("retry-model").addEventListener("change", function () { state.review.retryModel = this.value; renderRetryControls(); });
    el("btn-toggle-ai").addEventListener("click", function () {
        var panel = el("ai-review-panel");
        panel.open = !panel.open;
        this.setAttribute("aria-expanded", String(panel.open));
    });
    el("ai-review-panel").addEventListener("toggle", function () {
        el("btn-toggle-ai").setAttribute("aria-expanded", String(this.open));
    });
    el("btn-ai-review-start").addEventListener("click", function () { startAIReview(el("ai-review-scope").value); });
    el("btn-ai-review-selected").addEventListener("click", function () { startAIReview("selected"); });
    el("btn-ai-review-row").addEventListener("click", function () { startAIReview("row"); });
    el("btn-ai-review-stop").addEventListener("click", stopAIReview);
    el("btn-ai-review-resume").addEventListener("click", resumeAIReview);
    el("btn-ai-review-rollback").addEventListener("click", rollbackAIReview);
    ["ai-review-model", "ai-verifier-model", "ai-sensitive-model"].forEach(function (id) {
        el(id).addEventListener("change", function () { localStorage.setItem("lgt." + id, this.value); });
    });
    el("ai-auto-retry").addEventListener("change", function () {
        localStorage.setItem("lgt.aiAutoRetry", this.checked ? "1" : "0");
    });

    el("glossary-search").addEventListener("input", function () { state.glossary.search = this.value; renderGlossary(); });
    el("glossary-tabs").addEventListener("click", function (event) {
        var button = event.target.closest("[data-glossary-filter]");
        if (!button) return;
        state.glossary.filter = button.dataset.glossaryFilter;
        all("#glossary-tabs button").forEach(function (node) { node.classList.toggle("active", node === button); });
        renderGlossary();
    });
    el("glossary-body").addEventListener("click", function (event) {
        var edit = event.target.closest("[data-term-edit]");
        var promote = event.target.closest("[data-term-promote]");
        var remove = event.target.closest("[data-term-delete]");
        if (edit) editGlossaryTerm(edit.dataset.termEdit);
        else if (promote) promoteGlossaryTerm(promote.dataset.termPromote);
        else if (remove) deleteGlossaryTerm(remove.dataset.termDelete);
    });

}

var startupHealthTimer = null;
var startupHealthFlight = null;

function refreshStartupHealth() {
    if (startupHealthFlight) return startupHealthFlight;
    startupHealthFlight = checkServer().finally(function () {
        startupHealthFlight = null;
        clearTimeout(startupHealthTimer);
        startupHealthTimer = setTimeout(refreshStartupHealth, 30000);
    });
    return startupHealthFlight;
}

function init() {
    bindEvents();
    initReviewWorkspace();
    initGlossaryWorkspace();
    initHistoryWorkspace();
    renderFile();
    resetTaskDisplay();
    showPage(location.hash.slice(1) || "translate");
    refreshStartupHealth();
    // Paint and enable the configured API path before optional local discovery.
    // Recovery checkpoints are loaded when the user opens project history.
    loadModels(false).then(function () { loadModels(false, { discoverLocal: true }); });
}

window.LGT = {
    API: API,
    state: state,
    navigate: navigate,
    loadModels: loadModels,
    loadReview: loadReview,
    loadGlossary: loadGlossary,
    hasPendingReviewDraft: reviewHasPendingDraft,
};

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
else init();
