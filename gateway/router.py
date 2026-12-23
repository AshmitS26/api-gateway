from .config import Route


class RouteTable:
    def __init__(self, routes):
        self.routes = sorted(routes, key=lambda route: len(route.prefix), reverse=True)

    def match(self, path: str) -> Route | None:
        for route in self.routes:
            if route.prefix == "/" or path == route.prefix or path.startswith(route.prefix + "/"):
                return route
        return None
