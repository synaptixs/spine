module Shop
  class Cart
    def initialize
      @items = []
    end

    def add(item)
      validate(item)
      @items << item
      self.recount
      total
    end

    def total
      @items.size
    end

    def recount
      total
    end

    def self.build
      create_empty
    end

    class << self
      def create_empty
        new
      end
    end

    private

    def validate(item)
      item
    end
  end
end
