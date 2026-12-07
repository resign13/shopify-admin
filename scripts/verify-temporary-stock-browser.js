// Only for scripts/overdelivery-browser-fixture.py with its dedicated *_test DB.
async (page) => {
  const origin = 'http://127.0.0.1:5359';
  if (new URL(page.url()).origin !== origin) throw Error('Local inventory fixture required');
  const check = (ok, detail) => { if (!ok) throw Error(detail); };
  const dialog = page.getByRole('dialog');
  const button = (scope, name) => scope.getByRole('button', {name, exact:true});
  const input = name => dialog.getByRole('spinbutton', {name:name + ' M', exact:true});
  const desktopRow = page.locator('tbody tr').filter({hasText:'GT-2026-1'}).first();
  const phoneRow = page.locator('.m-stock-card').filter({hasText:'GT-2026-1'});
  const open = async (phone = false) => {
    await button(phone ? phoneRow : desktopRow, phone ? '登记' : '登记数量').click();
    await input('临时库存').waitFor();
    // Vue adds the enter transition on the next frame, on the overlay parent.
    await page.waitForFunction(() => {
      const drawer = document.querySelector('.inventory-registration');
      return drawer && !drawer.parentElement.className.includes('enter-')
        && getComputedStyle(drawer).transform === 'none';
    });
  };
  const verify = async (base, target, stock) => {
    for (const [field, expected] of [['临时库存',base],['临时待入库',target],['现货余额',stock],['合同未送',100],['待验货',0],['合格',0]]) {
      const actual = await input(field).inputValue();
      check(actual === String(expected), field + ': expected ' + expected + ', got ' + actual);
    }
  };
  const verifyDelta = async delta => {
    const cell = dialog.locator('.registration-quantity, .m-registration-grid > label').filter({has:page.getByRole('spinbutton', {name:'临时库存 M', exact:true})});
    await cell.getByText(delta, {exact:true}).waitFor();
    check(!await dialog.getByText(/转移后剩余/).count(), 'Redundant balance hint still rendered');
  };
  const save = async () => {
    const response = page.waitForResponse(r => r.url().endsWith('/api/admin/inventory/1') && r.request().method()==='PUT');
    await button(dialog,'保存修改').click();
    check((await response).ok(), 'Registration failed');
    await dialog.waitFor({state:'hidden'});
    await page.reload();
  };
  await page.setViewportSize({width:1440,height:960});
  await page.goto(origin + '/inventory?keyword=GT-2026-1');
  await open();
  await verify(0,0,10);
  await input('临时库存').fill('100');
  await input('临时待入库').fill('');
  await input('临时待入库').pressSequentially('68');
  await verifyDelta('+32');
  const colors = await dialog.locator('.registration-table .temp-cell').evaluateAll(cells => cells.map(c => {
    const style = getComputedStyle(c);
    return {header:c.tagName === 'TH', text:style.color, background:style.backgroundColor};
  }));
  const gold = 'rgb(144, 96, 0)';
  const headerFill = 'rgb(254, 243, 199)', bodyFill = 'rgb(255, 251, 235)';
  check(colors.filter(c => c.header).length === 2 && colors.some(c => !c.header) &&
    colors.every(c => c.background === (c.header ? headerFill : bodyFill) && (c.text === gold) === c.header), 'Temporary column colors: '+JSON.stringify(colors));
  await dialog.screenshot({path:'output/playwright/temporary-stock-desktop.png'});
  await save();
  await open();
  await verify(32,68,10);
  await input('临时待入库').fill('110');
  await dialog.locator('.transfer-error').filter({hasText:'还差 10 件'}).waitFor();
  check(await button(dialog,'保存修改').isDisabled(), 'Overdraw must be blocked');
  await input('临时待入库').fill('60');
  await verifyDelta('+8');
  await save();
  await page.setViewportSize({width:390,height:844});
  await open(true);
  await verify(40,60,10);
  await input('临时库存').fill('90');
  await input('临时待入库').fill('80');
  await verifyDelta('+30');
  const group = dialog.locator('.m-registration-grid > label.temporary');
  const layout = await group.evaluateAll(nodes => nodes.map(n => ({
    top:n.getBoundingClientRect().top, right:n.getBoundingClientRect().right,
    title:getComputedStyle(n.querySelector('span')).color,
    background:getComputedStyle(n).backgroundColor,
  })));
  check(layout.length===2 && layout[0].top===layout[1].top &&
    layout.every(n => n.title===gold && n.background===bodyFill && n.right<=390),
    'Mobile heading color or layout incorrect: '+JSON.stringify(layout));
  await dialog.locator('.m-registration-card').screenshot({path:'output/playwright/temporary-stock-mobile.png'});
  await save();
  await open(true);
  await verify(70,80,10);
  await button(dialog,'取消').click();
  await dialog.waitFor({state:'hidden'});
  await page.setViewportSize({width:1440,height:960});
  await button(desktopRow,'临时入库').click();
  await dialog.getByText('剩余临时库存',{exact:true}).waitFor();
  await dialog.getByText('10 → 90',{exact:true}).waitFor();
  await dialog.getByText('70',{exact:true}).waitFor();
  const received = page.waitForResponse(r => r.url().endsWith('/api/admin/inventory/1/temporary/receive') && r.request().method()==='POST');
  await button(dialog,'确认入库').click();
  check((await received).ok(), 'Receipt failed');
  await dialog.waitFor({state:'hidden'});
  await page.reload();
  await open();
  await verify(70,0,90);
  await button(dialog,'取消').click();
  await dialog.waitFor({state:'hidden'});
  return {typed68:32, backTo60:40, phoneTopUp:70, received:80, stock:90, remaining:70};
}
