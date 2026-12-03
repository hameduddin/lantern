#pragma once

#include <vector>

#include "fake/lib.hpp"

#define GEO_SCALE 2.0

namespace geo {

/// Base class of every shape.
class Shape {
public:
    virtual ~Shape() = default;
    virtual double area() const = 0;
};

class Circle : public Shape {
public:
    explicit Circle(double r) : r_(r) {}
    double area() const override;
    double radius() const { return r_; }

private:
    double r_;
};

template <typename T>
T twice(T x) {
    return x * T(2);
}

/// Sum of the areas of all shapes.
double total_area(const std::vector<const Shape*>& shapes);

}  // namespace geo
