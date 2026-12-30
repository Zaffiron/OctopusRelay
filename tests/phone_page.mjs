// Run by test_phone.py with ZCD's browser-check. The same browser is the computer and then the phone.
export default async ({ page }) => {
  const narrow = async where => {
    const width = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    if (width > 0) throw new Error(`${where} is ${width}px too wide`);
  };
  const dialog = page.getByRole("dialog");
  await page.getByRole("button", { name: "Phone", exact: true }).click();
  await dialog.getByRole("button", { name: "Turn it on" }).click();
  await dialog.getByRole("button", { name: "Show a code" }).click();
  const code = await dialog.locator(".code").innerText();
  await dialog.getByText("The address does not open").click();
  const address = await dialog.locator("details code").innerText();
  await narrow("The dialog");

  const phone = await page.context().newPage();
  await phone.setViewportSize({ width: 375, height: 800 });
  await phone.goto(address);
  await phone.getByLabel("Code").fill(code);
  await phone.getByRole("button", { name: "Connect" }).click();
  await phone.getByRole("button", { name: "New project" }).first().waitFor({ timeout: 10000 });
  if (await phone.getByRole("button", { name: "Phone", exact: true }).isVisible()) throw new Error("A phone can let others in");
  await phone.reload();  // It stays approved.
  await phone.getByRole("button", { name: "New project" }).first().waitFor({ timeout: 10000 });

  await dialog.getByRole("button", { name: "Close" }).click();
  await page.getByRole("button", { name: "Phone", exact: true }).click();
  await dialog.getByRole("button", { name: "Remove My phone" }).click();
  await dialog.getByRole("button", { name: "Remove My phone" }).waitFor({ state: "detached" });
  await phone.bringToFront();
  await phone.getByRole("heading", { name: "Connect this device" }).waitFor({ timeout: 10000 });
  await phone.close();
};
