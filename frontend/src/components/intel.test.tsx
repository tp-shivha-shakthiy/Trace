import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { compareFindings, type Finding } from "../lib/derive";
import type { DeveloperProfile, DomainStrength } from "../types";
import { InsightCard } from "./intel";

function finding(name: string, strength: DomainStrength, score: number): Finding {
  const developer = { username: "octocat", name: "Mona", avatar_url: null } as unknown as DeveloperProfile;
  const repositories = [
    { full_name: "octocat/tool", name: "tool", evidence: [{ type: "language", value: "Python" }] },
  ];
  return {
    id: name,
    developer,
    domain: { name, strength, score, repository_count: 1, repositories },
    summarySignal: null,
    signalCount: 1,
  };
}

function renderCard(item: Finding) {
  render(
    <MemoryRouter>
      <InsightCard finding={item} />
    </MemoryRouter>,
  );
}

describe("InsightCard", () => {
  it("shows an inferred domain as not demonstrated, without a score", () => {
    renderCard(finding("Backend", "inferred", 0));
    expect(screen.getByText("inferred")).toBeTruthy();
    expect(screen.getByText("Not demonstrated, not scored")).toBeTruthy();
    expect(screen.queryByText(/evidence score/)).toBeNull();
  });

  it("shows the score of a demonstrated domain", () => {
    renderCard(finding("Backend", "moderate", 0.53));
    expect(screen.getByText("moderate")).toBeTruthy();
    expect(screen.getByText("0.53")).toBeTruthy();
    expect(screen.queryByText(/Not demonstrated/)).toBeNull();
  });
});

describe("compareFindings", () => {
  it("lists inferred domains after every demonstrated one", () => {
    const items = [finding("Data", "inferred", 0), finding("Web", "emerging", 0.07), finding("ML", "strong", 0.9)];
    expect(items.sort(compareFindings).map((f) => f.domain.name)).toEqual(["ML", "Web", "Data"]);
  });
});
