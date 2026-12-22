import assert from "node:assert/strict";
import test from "node:test";
import { bookName, bookOf, canExport, shownBook, toExport } from "../src/pages/comic/books.ts";

const book = (id, part = {}) => ({ id, title: id, kind: "pdf", chosen: true, ready: true, exported: "", texts: 2, todo: 0, ...part });

test("a text belongs to the innermost book around it", () => {
  const books = [book(""), book("第1话"), book("第1话/番外"), book("第10话.pdf")];
  const found = (path) => bookOf(books, path).id;
  assert.equal(found("第1话/001.png/r0001"), "第1话");
  assert.equal(found("第1话/番外/001.png"), "第1话/番外");
  assert.equal(found("第10话.pdf/0001/r0002"), "第10话.pdf");
  assert.equal(found("001.png"), "");
  assert.equal(bookOf([book("第1话")], "第10话/001.png"), null);
});

test("the first chosen book is shown until another is wanted", () => {
  const comic = { books: [book("a", { chosen: false }), book("b"), book("c")] };
  assert.equal(shownBook(comic, null).id, "b");
  assert.equal(shownBook(comic, "c").id, "c");
  assert.equal(shownBook(comic, "a").id, "b");
  assert.equal(shownBook({ books: [] }, "a"), null);
});

test("an export starts with what is new", () => {
  const books = [book("a", { exported: "/a" }), book("b"), book("c", { ready: false }), book("d", { chosen: false })];
  assert.deepEqual(toExport(books), ["b"]);
  assert.deepEqual(toExport([books[0], books[2]]), ["a"]);
  assert.equal(canExport(book("a", { ready: false, todo: 2 })), false);
  assert.equal(canExport(book("a", { ready: false, todo: 1 })), true);
});

test("files are named without their ending", () => {
  assert.equal(bookName({ title: "上/第1.5话.pdf", kind: "pdf" }), "上/第1.5话");
  assert.equal(bookName({ title: "第1.5话", kind: "folder" }), "第1.5话");
});
