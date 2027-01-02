import { expect, test } from "@playwright/test";

/* Against the mock API, through the console proxy: the label has to survive a
   reload, which only a stored label does. */

test("a label is stored, survives a reload and can be taken back", async ({ page, request }) => {
  await request.delete("http://127.0.0.1:4318/findings/501/mark");
  await page.goto("/reviews/gitlab-label");
  const bar = page.getByTestId("finding-label");
  await expect(bar).toContainText("Nothing is posted to the MR.");

  await bar.getByRole("button", { name: "False positive" }).click();
  await expect(bar).toContainText("Labelled a false positive");
  await expect(bar.getByRole("button", { name: "Undo" })).toBeFocused();
  await page.reload();
  await expect(bar).toContainText("Labelled a false positive");

  await bar.getByRole("button", { name: "Undo" }).click();
  await expect(bar.getByRole("button", { name: "Real bug" })).toBeFocused();
  await page.reload();
  await expect(bar.getByRole("button", { name: "Real bug" })).toBeVisible();
});

test("the back button shows the stored label, not the page from before it", async ({ page, request }) => {
  await request.delete("http://127.0.0.1:4318/findings/501/mark");
  await page.goto("/reviews/gitlab-label");
  const bar = page.getByTestId("finding-label");
  await bar.getByRole("button", { name: "Real bug" }).click();
  await expect(bar).toContainText("Labelled a real bug");
  await page.getByRole("link", { name: "All reviews" }).click();
  await expect(page).toHaveURL(/\/reviews$/);
  await page.goBack();
  await expect(bar).toContainText("Labelled a real bug");
});
