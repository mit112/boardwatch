import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { SavedViews } from "../components/SavedViews";

const KEY = "boardwatch.queue.views";
const names = () => (JSON.parse(window.localStorage.getItem(KEY) ?? "[]") as { name: string }[]).map((v) => v.name);

beforeEach(() => {
  window.localStorage.clear();
});

it("keeps views another window saved since this page was opened, on a save and on a delete", () => {
  render(<SavedViews current={{ query: "x" }} onApply={vi.fn()} onError={vi.fn()} />);
  window.localStorage.setItem(KEY, JSON.stringify([{ name: "Other window", view: { query: "y" } }]));
  fireEvent.click(screen.getByRole("button", { name: /save/i }));
  fireEvent.change(screen.getByLabelText("View name"), { target: { value: "Mine" } });
  fireEvent.submit(screen.getByLabelText("View name"));
  expect(names()).toEqual(["Other window", "Mine"]);

  window.localStorage.setItem(
    KEY,
    JSON.stringify([...names(), "Third"].map((name) => ({ name, view: { query: "y" } }))),
  );
  fireEvent.click(screen.getByRole("button", { name: "Delete the saved view Mine" }));
  expect(names()).toEqual(["Other window", "Third"]);
});
