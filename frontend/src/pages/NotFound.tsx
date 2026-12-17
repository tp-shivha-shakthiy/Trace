import { Link } from "react-router-dom";
import { EmptyState, PageHeader, Panel } from "../components/ui";

export default function NotFound() {
  return (
    <>
    <PageHeader title="Page not found" />
    <Panel>
      <EmptyState
        icon="search"
        title="Nothing at this address"
        description="This address does not match any TRACE page."
        actions={
          <Link to="/" className="btn btn-primary">
            Go to overview
          </Link>
        }
      />
    </Panel>
    </>
  );
}
