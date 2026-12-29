// Run by test_dashboard.py with ZCD's browser-check against a real dashboard. The goal and step hold HTML.
export default async ({ page }) => {
  const see = text => page.locator("#project").getByText(text).first().waitFor({ timeout: 10000 });
  await see("Not running.");
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await see("Finished.");
  await see("<img src=x onerror=document.title='broken'>");
  if (await page.locator("img").count() || await page.title() !== "Octopus Relay") throw new Error("A goal was read as HTML");
  if (await page.getByRole("button", { name: /^(Run|Pause|Resume)$/ }).count()) throw new Error("Nothing is left to run");
  await page.getByRole("button", { name: "AI services" }).click();
  await page.getByRole("heading", { name: "echo" }).first().waitFor();
  const text = await page.locator("#providers").innerText();
  for (const part of [" of 10 per minute", "public, private and confidential data", "Priority"])
    if (!text.includes(part)) throw new Error(`Missing "${part}" in: ${text}`);
  if (/\[object|undefined|NaN/.test(text)) throw new Error(text);
  const width = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  if (width > 0) throw new Error(`The page is ${width}px too wide`);
};
