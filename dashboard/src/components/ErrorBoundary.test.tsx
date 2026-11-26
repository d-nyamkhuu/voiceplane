import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ErrorBoundary } from "./ErrorBoundary";
import { StatusBadge } from "./Badges";

function Boom(): never {
  throw new Error("kaboom");
}

describe("ErrorBoundary", () => {
  it("renders the fallback with the error message and reports the error", () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <ErrorBoundary>
        <Boom />
      </ErrorBoundary>
    );
    expect(screen.getByText("Something went wrong in the dashboard")).toBeInTheDocument();
    expect(screen.getByText("kaboom")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /reload dashboard/i })).toBeInTheDocument();
    expect(
      consoleError.mock.calls.some((args) => String(args[0]).includes("Dashboard render error"))
    ).toBe(true);
  });

  it("renders children when nothing throws", () => {
    render(
      <ErrorBoundary>
        <StatusBadge status="warm" label="Warm pool" />
      </ErrorBoundary>
    );
    expect(screen.getByText("Warm pool")).toBeInTheDocument();
  });
});
