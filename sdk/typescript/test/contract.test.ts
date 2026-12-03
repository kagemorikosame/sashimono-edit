// 契約試験 アプリが書き出した仕様書（openapi.json）と、SDK の型（src/schema.ts）が食い違ったら落ちる
// 仕様書の写しがアプリの今の仕様書と同じかは、Python の試験（tests/http_api/test_openapi.py）と
// 往復の試験（roundtrip.test.ts 起動した受け口の /v1/openapi.json と比べる）が見る

import { readFile } from "node:fs/promises";

import openapiTS, { COMMENT_HEADER, astToString } from "openapi-typescript";
import { describe, expect, expectTypeOf, it } from "vitest";

import {
  SUPPORTED_API_MAJOR,
  majorOf,
  type OperationArgs,
  type OperationName,
} from "../src/index.js";

const specUrl = new URL("../openapi.json", import.meta.url);
const schemaUrl = new URL("../src/schema.ts", import.meta.url);

interface Spec {
  info: { version: string };
  paths: Record<string, Record<string, { operationId: string }>>;
}

async function readSpec(): Promise<Spec> {
  return JSON.parse(await readFile(specUrl, "utf-8")) as Spec;
}

function normalize(text: string): string {
  return text.replace(/\r\n/g, "\n");
}

describe("仕様書と型", () => {
  it("型は仕様書から作り直した物と同じ", async () => {
    // 仕様書だけ書き出して型を作り直し忘れると、引数を足した操作を SDK から呼べず、
    // 消した引数を型の上では渡せてしまう（受け口は知らない引数として断る）
    const generated = COMMENT_HEADER + astToString(await openapiTS(specUrl));
    const committed = await readFile(schemaUrl, "utf-8");
    expect(normalize(committed)).toBe(normalize(generated));
  });

  it("仕様書の契約の版はこの SDK が話せる版", async () => {
    // アプリの契約の頭の数を上げたのに SDK を据え置くと、checkVersion が通らず何も呼べない
    const spec = await readSpec();
    expect(majorOf(spec.info.version)).toBe(SUPPORTED_API_MAJOR);
  });

  it("仕様書の操作はどれも型の操作の名前にある", async () => {
    // 操作の道が型の名前から漏れると、その操作を call で呼べない
    const spec = await readSpec();
    const service = new Set(["api_info", "list_operations", "submit_job", "get_job", "cancel_job"]);
    const ids = Object.entries(spec.paths)
      .filter(([path]) => path.startsWith("/v1/operations/"))
      .flatMap(([, item]) => Object.values(item).map((operation) => operation.operationId));
    expect(ids.length).toBeGreaterThan(10);
    const schema = await readFile(schemaUrl, "utf-8");
    for (const id of ids) {
      expect(service.has(id)).toBe(false);
      expect(schema).toContain(`    ${id}: {`);
    }
  });

  it("操作の引数の型は契約のスキーマの必須と型を持つ", () => {
    // 必須の引数が省けると、型は通るのに受け口が「足りない引数」で断る
    expectTypeOf<OperationArgs<"add_text">>().toHaveProperty("text").toEqualTypeOf<string>();
    expectTypeOf<OperationArgs<"get_project">>().toEqualTypeOf<Record<string, never>>();
    expectTypeOf<"add_text">().toExtend<OperationName>();
    expectTypeOf<"submit_job">().not.toExtend<OperationName>();
    // 出していない操作（保存・取り消し）は名前の型に無い 型が通ると、呼べると思って組んだ
    // 道具が実行して初めて「そんな操作はありません」に当たる
    expectTypeOf<"save_project">().not.toExtend<OperationName>();
    expectTypeOf<"undo">().not.toExtend<OperationName>();
  });
});
