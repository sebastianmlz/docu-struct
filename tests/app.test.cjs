const assert = require("node:assert/strict");
const { test } = require("node:test");

const elements = {};
global.document = {
    addEventListener(event, handler) {
        if (event === "DOMContentLoaded") handler();
    },
    querySelectorAll: () => [],
    getElementById(id) {
        const classes = new Set();
        return elements[id] ??= {
            classList: { add: name => classes.add(name), remove: name => classes.delete(name) },
            addEventListener(event, handler) { this[event] = handler; },
            scrollIntoView() {},
            classes,
        };
    },
};
require("../src/docustruct/web/static/js/app.js");

async function processFile(status, body) {
    global.fetch = async () => Response.json(body, { status });
    elements.fileInput.files = [new File(["test"], "sample.pdf")];
    elements.fileInput.change();
    await elements.btnProcess.click();
    assert.equal(elements.errorAlert.classes.has("hidden"), false);
}

test("shows the API error message", async () => {
    await processFile(400, { code: "empty_file", message: "The uploaded file is empty." });
    assert.equal(elements.errorAlertTitle.textContent, "Analysis failed");
    assert.equal(elements.errorAlertMessage.textContent, "The uploaded file is empty.");
});

test("shows partial results with all page notices", async () => {
    await processFile(200, {
        status: "partial_success",
        message: "Some pages failed.",
        errors: [{ message: "Page 2 failed." }, { message: "Page 4 failed." }],
        metrics: { timestamp: "2026-01-01", total_pages_processed: 4, duration_seconds: 1 },
        data: {
            filename: "sample.pdf", document_id: "test", global_metadata: {}, pages: [],
            unified_tables: [], extracted_credentials: [], extracted_signatures: [],
        },
    });
    assert.equal(elements.resultsSection.classes.has("hidden"), false);
    assert.equal(elements.errorAlertTitle.textContent, "Some pages failed.");
    assert.equal(elements.errorAlertMessage.textContent, "Page 2 failed. Page 4 failed.");
});
