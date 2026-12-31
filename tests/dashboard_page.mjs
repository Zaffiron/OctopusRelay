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
  // Simulated services may see everything, so all of them belong to the first group, and the others stay away.
  await page.getByRole("heading", { name: "Private", exact: true }).waitFor();
  if (await page.getByRole("heading", { name: /^Public/ }).count()) throw new Error("An empty group is shown");
  const text = await page.locator("#providers").innerText();
  for (const part of [" of 100 per minute", "public, private and confidential data", "Priority"])
    if (!text.includes(part)) throw new Error(`Missing "${part}" in: ${text}`);
  if (/\[object|undefined|NaN/.test(text)) throw new Error(text);
  const checks = page.locator(".account-checks");
  await checks.getByRole("heading", { name: "Account checks" }).waitFor();
  await checks.getByRole("heading", { name: "Shared machine and building rules" }).waitFor();
  const checksText = await checks.innerText();
  for (const part of ["providers listed", "Phone number or SMS verification", "Show each provider's checks"])
    if (!checksText.includes(part)) throw new Error(`Missing "${part}" in: ${checksText}`);
  await checks.getByText("Show each provider's checks").click();
  await checks.getByText("Gonka Broker (gonkabroker)").waitFor();
  if (/\[object|undefined|NaN/.test(await checks.innerText())) throw new Error(await checks.innerText());
  // The simulated models approve everything and write nothing useful: half of the reviews are right.
  const compare = page.locator(".compare");
  await compare.getByRole("button", { name: /^Compare/ }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Compare them" }).click();
  await compare.getByRole("button", { name: "Pause" }).waitFor({ timeout: 10000 });
  await compare.getByRole("button", { name: "Compare again" }).waitFor({ timeout: 45000 });
  if (!(await compare.innerText()).includes("3 of 6")) throw new Error(await compare.innerText());
  await compare.getByText("Show each exercise").click();
  await compare.getByText("Find a fault in paging: wrong result").first().waitFor();
  if (/\[object|undefined|NaN|null/.test(await compare.innerText())) throw new Error(await compare.innerText());
  const width = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  if (width > 0) throw new Error(`The page is ${width}px too wide`);
};
