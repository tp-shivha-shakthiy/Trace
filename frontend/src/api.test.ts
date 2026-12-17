import { describe, expect, it, vi } from "vitest";
import { ApiError, getBackendAssessment } from "./api";
import { assessedFixture, jsonResponse } from "./test/assessmentFixture";

describe("getBackendAssessment", () => {
  it("requests the owner endpoint with the session cookie", async () => {
    const fetchMock = vi.fn(async () => jsonResponse(assessedFixture()));
    vi.stubGlobal("fetch", fetchMock);

    const result = await getBackendAssessment();

    expect(result.assessment_status).toBe("assessed");
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/me/assessments/backend",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("raises ApiError 401 with the API's detail when signed out", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ detail: "Not authenticated" }, 401)));

    const error = await getBackendAssessment().catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(401);
    expect((error as ApiError).message).toBe("Not authenticated");
  });

  it("keeps a status fallback for non-JSON server errors", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("boom", { status: 500 })));

    const error = await getBackendAssessment().catch((e: unknown) => e);

    expect((error as ApiError).status).toBe(500);
    expect((error as ApiError).message).toBe("Request failed with status 500");
  });
});
