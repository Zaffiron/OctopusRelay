// Run by test_coder.py with ZCD's browser-check. AI-Companion-Z is beside the project, and its model server is off.
export default async ({ page }) => {
  await page.locator("#show-providers").click();
  await page.getByRole("button", { name: "Add Qwen4 Local" }).click();
  const form = page.getByRole("dialog");
  for (const box of await form.getByRole("checkbox").all()) if (await box.isVisible()) await box.check();
  const width = () => page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  if (await width() > 0) throw new Error("The form is too wide");
  await form.getByRole("button", { name: "Add", exact: true }).click();
  const providers = page.locator("#providers");
  await providers.getByText("Its model server is not running").waitFor({ timeout: 10000 });
  if (await page.getByRole("button", { name: "Add Qwen4 Local" }).count()) throw new Error("It is still offered");
  if (/\[object|undefined|NaN|null/.test(await providers.innerText())) throw new Error(await providers.innerText());
  if (await width() > 0) throw new Error("The page is too wide");
};
