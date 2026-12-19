'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {DatabaseSync}=require('node:sqlite');
const {eligible,classify,trusted,run}=require('../claim82.cjs');

test('reject another origin and stop on verification or login failures',()=>{
  assert(!trusted('https://www.twitch.tv.example.org/login'));
  assert(!trusted('https://www.twitch.tv/settings'));
  assert(trusted('https://www.twitch.tv/drops/inventory'));
  assert.equal(classify('This username does not exist.'),'USERNAME_NOT_FOUND');
  assert.equal(classify('Enter verification code'),'MANUAL_CHECK');
  assert.equal(classify('Too many attempts'),'RATE_LIMIT');
});
test('no browser navigation after allocation or delivery',async()=>{
  const db=new DatabaseSync(':memory:');
  db.exec(`CREATE TABLE twitch_accounts(id,username,status,target_campaign_id,assigned_product_alias,password);
    CREATE TABLE afk_stock_items(payload,delivered_ref,delivered_at,status);
    INSERT INTO twitch_accounts VALUES(82,'setchano147','idle','f7bc6f24-22e9-4c97-a700-ef2703a4e424','twitch_drops_rust','test')`);
  assert(eligible(db));
  db.exec("INSERT INTO afk_stock_items VALUES('Twitch: setchano147:test',null,null,'available')");
  assert.equal(await run({locator:()=>null},db),'ACCOUNT_NOT_ELIGIBLE');
  db.exec("UPDATE afk_stock_items SET status='delivered'");
  assert(!eligible(db));
  db.exec("UPDATE afk_stock_items SET status='retired_poe2_realloc'");
  assert(eligible(db));
  db.exec("UPDATE twitch_accounts SET status='promoted'");
  assert(!eligible(db));
  db.close();
});
