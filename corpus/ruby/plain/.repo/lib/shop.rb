require "shop/cart"

def checkout
  Shop::Cart.build
  format_total(3)
end

def format_total(n)
  n
end

checkout
