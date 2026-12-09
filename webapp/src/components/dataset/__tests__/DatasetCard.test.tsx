import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import type { DatasetWithUrls } from "@/lib/api-client";
import { DatasetCard } from "../DatasetCard";

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: ReactNode }) => <a href="/dataset">{children}</a>,
}));

const dataset: DatasetWithUrls = {
  id: "climate-risk-index/census-boundaries",
  slug: "census-boundaries",
  name: "Census cartographic boundaries",
  tags: { agency: ["US Census Bureau"] },
  created_at: "2026-12-09T00:00:00Z",
  updated_at: "2026-12-09T00:00:00Z",
};

describe("DatasetCard word wrapping", () => {
  it("wraps titles and tag labels at word boundaries instead of splitting words", () => {
    render(<DatasetCard dataset={dataset} collectionSlug="climate-risk-index" />);

    for (const label of [dataset.name, "US Census Bureau"]) {
      const element = screen.getByText(label);
      expect(element).toHaveClass("break-normal", "hyphens-none");
      for (const forcedBreak of ["break-all", "break-words", "hyphens-auto"]) {
        expect(element).not.toHaveClass(forcedBreak);
      }
    }
  });
});
