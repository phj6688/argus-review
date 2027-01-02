import { expect, test } from "@playwright/test";

/* The label buttons may claim a result only after the API confirmed it. */

test("a label shows as saved only after the API answered", async ({ page }, info) => {
  const sent: string[] = [];
  let answer = () => {};
  const held = new Promise<void>((resolve) => { answer = resolve; });
  await page.route("**/api/argus/findings/1/mark", async (route) => {
    sent.push(`${route.request().method()} ${route.request().postData()}`);
    await held;
    await route.fulfill({ status: 201, json: { id: 1, finding_id: 1, mark: "real" } });
  });
  await page.goto("/reviews/acme-web-142");
  const bar = page.getByTestId("finding-label").first();
  await bar.getByRole("button", { name: "Real bug" }).click();
  await expect(bar).toContainText("Saving");
  await expect(bar).not.toContainText("Labelled");
  await expect(bar.getByRole("button", { name: "False positive" })).toBeDisabled();
  answer();
  await expect(bar).toContainText("Labelled a real bug");
  expect(sent).toEqual(['POST {"mark":"real"}']);
  await page.screenshot({ path: `e2e/screenshots/finding-label-${info.project.name}.png`, fullPage: true });
});

for (const [how, login] of [
  ["a redirect to a login page", { status: 302, headers: { location: "/login" } }],
  ["a login page with status 200", { status: 200, contentType: "text/html", body: "<h1>Log in</h1>" }],
] as const) test(`${how} does not count as saved`, async ({ page }) => {
  await page.route("**/api/argus/findings/1/mark", (route) => route.fulfill(login));
  await page.goto("/reviews/acme-web-142");
  const bar = page.getByTestId("finding-label").first();
  await bar.getByRole("button", { name: "Real bug" }).click();
  await expect(bar.getByRole("alert")).toBeVisible();
  await expect(bar).not.toContainText("Labelled");
});

test("a refused label says so and keeps the buttons", async ({ page }) => {
  await page.route("**/api/argus/findings/1/mark", (route) =>
    route.fulfill({ status: 500, contentType: "application/json", body: "{}" }));
  await page.goto("/reviews/acme-web-142");
  const bar = page.getByTestId("finding-label").first();
  await bar.getByRole("button", { name: "False positive" }).click();
  await expect(bar.getByRole("alert")).toHaveText("Argus did not confirm the label. Try again, or reload the page to see what is stored.");
  await expect(bar).not.toContainText("Labelled");
  await expect(bar.getByRole("button", { name: "False positive" })).toBeEnabled();
});
